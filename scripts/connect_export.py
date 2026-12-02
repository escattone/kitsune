#!/usr/bin/env python
"""Export connect.mozilla.org from the Khoros Community API v2.

A clean export straight from the API -- messages plus the related tables --
independent of the Fivetran event data in BigQuery.

Needs KHOROS_API_TOKEN, the access token Khoros issued us. Cloudflare turns away
any API call without it:

    export KHOROS_API_TOKEN=$(security find-generic-password -s khoros-connect-api-token -w)

That is enough for everything public on Connect, post bodies included. Email
and sso_id also need an account -- see fetch-users.

Tables it produces:
    messages          one row per post, 53 fields, including body HTML
    users             everyone who posted or voted, with flags saying which
    message_images    images in each post, from the body HTML and the API
    message_labels    the curated labels on a message
    message_tags      the free-text tags on a message
    message_kudos     one row per kudo: who gave it, on what, and when
    image_files       every downloaded image file and where it ended up
    boards            one row per exported board, with its settings
    ranks             the reputation ladder and staff badges

Run it through uv so it picks up the project's requests -- the system Python
doesn't have it. One command does the lot:

    uv run scripts/connect_export.py refresh

That clears the old data, fetches everything, and loads it into BigQuery and the
GCS bucket. Expect seven to eight hours, nearly all of it kudos, labels and
tags. It checks your Google Cloud access first, so a stale gcloud token fails in
seconds rather than after eight hours.

If a step fails, everything up to it is saved. Carry on with:

    uv run scripts/connect_export.py refresh --resume

Without --resume it starts over, which would throw that progress away.

The individual steps are still there for when you want to redo one part:

    fetch-references   boards and ranks
    fetch-messages     the sweep, about 95 requests
    fetch-labels       one request per labelled message
    fetch-tags         one request per tagged message
    fetch-kudos        one request per message with kudos, ~26,600 of them
    fetch-users        email and sso_id, ~117 requests, needs an account
    fetch-images       three sizes of each image, ~14,500 files and 2 GB
    load               push to BigQuery, and to the bucket unless --no-bucket
    clean              delete local data so the next run starts fresh

Everything writes to DEFAULT_OUT unless you pass --out.

Watch out for one thing if you run the steps by hand: each fetch step skips what
it already has, so without a clean first the run finishes in seconds, says it
worked, and picks up nothing new. `refresh` handles that for you. Khoros cannot
tell us what changed since last time, so a full re-fetch is the only way to see
new and edited posts.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import requests

# Fivetran owns mozilla_connect and can drop and recreate its tables, so this
# export goes somewhere it won't be clobbered.
BQ_PROJECT = "moz-fx-sumo-prod"
BQ_DATASET = "mozilla_connect_content"

# Where the image files go. US multi-region, uniform access, public access
# prevention enforced. `load` uploads here by default; override with --bucket,
# or skip the upload entirely with --no-bucket.
GCS_BUCKET = "gs://sumo-prod-prod-connect-images"

# An absolute path, so the output lands in the same place wherever you run from.
# A relative default drops a couple of gigabytes into the repo if you happen to
# be sitting in it.
DEFAULT_OUT = Path.home() / "connect-export"

LIQL_LIMIT = 1000  # Khoros caps LIMIT at 1000.
# Cloudflare turns away any API call that doesn't carry our token in this header.
API_TOKEN_HEADER = "x-khoros-api-access"
# Khoros allows 600 API requests per 5 minutes from one IP address, so 2 a
# second. The pause plus about 0.23s of latency keeps us near 1.4.
#
# 0.25s draws a 429 on roughly one request in seven; 0.5s draws none at all.
# The retries cope either way, and the shorter pause is barely faster once the
# retry waits are counted -- about 0.70s per request against 0.80s -- so the
# only real difference is how hard we lean on a production service.
#
# Note this applies to API calls only. Image downloads run concurrently with no
# per-request pause: they come from a Cloudflare-fronted service that handled
# 14,586 files at roughly 12 a second without a single 429.
REQUEST_PAUSE = 0.5
# 8 attempts of doubling waits adds up to about four minutes.
#
# Khoros throttles, and it isn't rare: on a long run at roughly 4 requests a
# second, about one request in seven comes back 429. Every one so far has
# succeeded on the first retry a second later, so the answer is to wait and try
# again, not to slow the whole job down. Short runs rarely see one at all, which
# suggests a rolling quota rather than a cap on instantaneous rate.
MAX_RETRIES = 8

DEFAULT_BOARDS = ["discussions", "ideas"]

# Verified as one working SELECT against the live API. Two traps here:
# `include_hidden_messages` is rejected even though SELECT * returns it, and a
# single bad field rejects the whole query with no clue which one. Test any
# addition on its own before adding it.
MESSAGE_FIELDS = [
    "id",
    "subject",
    "body",
    "teaser",
    "search_snippet",
    "language",
    "message_type",
    "href",
    "view_href",
    "post_time",
    "last_publish_time",
    "depth",
    "is_image_comment",
    "parent.id",
    "topic.id",
    "conversation.id",
    "conversation.style",
    "conversation.messages_count",
    "conversation.solved",
    "conversation.last_post_time",
    "board.id",
    "author.id",
    "author.login",
    "author.view_href",
    "author.rank.id",
    "author.rank.name",
    "author.rank.position",
    "author.last_visit_time",
    "author.online_status",
    "author.deleted",
    "current_revision.id",
    "current_revision.revision_num",
    "current_revision.last_edit_time",
    "current_revision.last_edit_author.id",
    "current_revision.last_edit_author.login",
    "status.key",
    "status.name",
    "status.completed",
    "moderation_status",
    "is_solution",
    "can_accept_solution",
    "read_only",
    "edit_frozen",
    "is_promoted",
    "placeholder",
    "excluded_from_kudos_leaderboards",
    "popularity",
    "metrics.views",
    "kudos.sum(weight)",
    "replies.count(*)",
    "labels.count(*)",
    "tags.count(*)",
    "images.count(*)",
]

IMG_SRC = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"']", re.IGNORECASE)
IMAGE_ID = re.compile(r"/image-id/([^/?\"']+)")

# Sizes to keep. medium suits inline display, large the detail view, and
# original is the only one we can't regenerate later.
#
# Khoros builds these on demand and the URL can be written by hand from the
# image ID, so no API call is needed per image. The px hint in the API's own
# hrefs (999 for large, 400 for medium) can be left off.
IMAGE_VARIANTS = ["original", "large", "medium"]
IMAGE_URL = "https://{domain}/t5/image/serverpage/image-id/{image_id}/image-size/{variant}"

# Content types Khoros serves, mapped to a file extension.
IMAGE_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/svg+xml": ".svg",
}
DOWNLOAD_WORKERS = 6


class KhorosError(RuntimeError):
    pass


def raise_if_blocked(response):
    """Say so plainly when Cloudflare answered instead of Khoros."""
    if response.status_code == 403 and response.headers.get("cf-mitigated"):
        raise KhorosError("Cloudflare blocked the request -- check KHOROS_API_TOKEN")


def backoff_seconds(response, attempt):
    """How long to wait before retrying, doubling with each attempt.

    Khoros sends `Retry-After: 0` with its 429s, which taken at face value means
    "retry immediately" -- that just burns every attempt in milliseconds and
    fails. So Retry-After can lengthen the wait but never shorten it below what
    doubling would give.
    """
    exponential = 2**attempt
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            # Usually a number of seconds, but may be an HTTP date we can't use.
            return min(max(float(retry_after), exponential), 300)
        except ValueError:
            pass
    return exponential


class KhorosClient:
    def __init__(self, domain, api_token, session_key=None):
        self.base = f"https://{domain}/api/2.0"
        self.session = requests.Session()
        self.session.headers["Accept"] = "application/json"
        self.session.headers[API_TOKEN_HEADER] = api_token
        # Anonymous is fine for public content; only send a key if we have one.
        self.authenticated = bool(session_key)
        if session_key:
            self.session.headers["li-api-session-key"] = session_key

    def query(self, liql):
        """Run one LiQL query and hand back the response's data block."""
        url = f"{self.base}/search?q={quote(liql)}"

        for attempt in range(MAX_RETRIES):
            try:
                response = self.session.get(url, timeout=90)
            except requests.RequestException as exc:
                # Timeouts and dropped connections are as transient as a 429 and
                # just as survivable. A read timeout on one slow page killed a
                # whole sync before this was here.
                wait = 2**attempt
                print(f"  {type(exc).__name__}, retrying in {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue

            # 429 = rate limited, 5xx = transient. Back off and retry.
            if response.status_code == 429 or response.status_code >= 500:
                wait = backoff_seconds(response, attempt)
                print(
                    f"  HTTP {response.status_code}, retrying in {wait:g}s",
                    file=sys.stderr,
                )
                time.sleep(wait)
                continue

            raise_if_blocked(response)
            response.raise_for_status()
            payload = response.json()

            # Khoros returns HTTP 200 with an error body, so check the envelope too.
            if payload.get("status") != "success":
                raise KhorosError(f"{payload.get('message')} -- query was: {liql[:200]}")

            return payload.get("data", {})

        raise KhorosError(f"gave up after {MAX_RETRIES} attempts: {liql[:150]}")

    def page(self, liql, cursor=None):
        """Fetch one page, returning (items, next_cursor)."""
        if cursor:
            liql = f"{liql} CURSOR '{cursor}'"
        data = self.query(liql)
        return data.get("items", []), data.get("next_cursor")


def as_int(value):
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def nested(item, *path):
    """Walk down nested dicts, e.g. nested(msg, 'author', 'rank', 'name')."""
    value = item
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def flatten_message(item):
    """Turn Khoros's nested JSON into flat columns.

    Names line up with the BigQuery event tables where they overlap
    (message_uid, conversation_uid) so the two can still be joined.
    """
    body = item.get("body") or ""
    message_uid = as_int(item.get("id"))
    conversation_uid = as_int(nested(item, "conversation", "id"))

    return {
        "message_uid": message_uid,
        "conversation_uid": conversation_uid,
        "parent_message_uid": as_int(nested(item, "parent", "id")),
        "topic_message_uid": as_int(nested(item, "topic", "id")),
        "depth": item.get("depth"),
        # depth is the obvious signal, but the opening post also carries its own
        # ID as the conversation ID, which holds when depth comes back missing.
        "is_topic": item.get("depth") == 0 or message_uid == conversation_uid,
        "is_image_comment": item.get("is_image_comment"),
        "board_slug": nested(item, "board", "id"),
        "message_type": item.get("message_type"),
        "href": item.get("href"),
        "view_href": item.get("view_href"),
        "subject": item.get("subject"),
        "body_html": body,
        "body_chars": len(body),
        "teaser": item.get("teaser"),
        "search_snippet": item.get("search_snippet"),
        "language": item.get("language"),
        "post_time": item.get("post_time"),
        "last_publish_time": item.get("last_publish_time"),
        "thread_style": nested(item, "conversation", "style"),
        "thread_messages_count": nested(item, "conversation", "messages_count"),
        "thread_solved": nested(item, "conversation", "solved"),
        "thread_last_post_time": nested(item, "conversation", "last_post_time"),
        "author_uid": as_int(nested(item, "author", "id")),
        "author_login": nested(item, "author", "login"),
        "revision_id": nested(item, "current_revision", "id"),
        "revision_num": nested(item, "current_revision", "revision_num"),
        "last_edit_time": nested(item, "current_revision", "last_edit_time"),
        "last_edit_author_login": nested(item, "current_revision", "last_edit_author", "login"),
        # Ideas workflow state -- null on forum posts.
        "status_key": nested(item, "status", "key"),
        "status_name": nested(item, "status", "name"),
        "status_completed": nested(item, "status", "completed"),
        "moderation_status": item.get("moderation_status"),
        "is_solution": item.get("is_solution"),
        "can_accept_solution": item.get("can_accept_solution"),
        "read_only": item.get("read_only"),
        "edit_frozen": item.get("edit_frozen"),
        "is_promoted": item.get("is_promoted"),
        "placeholder": item.get("placeholder"),
        "excluded_from_kudos_leaderboards": item.get("excluded_from_kudos_leaderboards"),
        "popularity": item.get("popularity"),
        "views": nested(item, "metrics", "views"),
        "kudos_weight": as_int(nested(item, "kudos", "sum", "weight")),
        "reply_count": as_int(nested(item, "replies", "count")),
        "label_count": as_int(nested(item, "labels", "count")),
        "tag_count": as_int(nested(item, "tags", "count")),
        "image_count": as_int(nested(item, "images", "count")),
    }


def extract_author(item):
    """Pull an author record out of a message.

    The users collection returns zero rows to anonymous callers, so the only
    way to get author details is to collect them as we sweep. These feed the
    users table, along with the people found while fetching kudos -- see
    derive_users. Anyone who registered and never posted or voted is invisible.
    """
    uid = as_int(nested(item, "author", "id"))
    if uid is None:
        return None
    return {
        "user_uid": uid,
        "login": nested(item, "author", "login"),
        "view_href": nested(item, "author", "view_href"),
        "rank_id": as_int(nested(item, "author", "rank", "id")),
        "rank_name": nested(item, "author", "rank", "name"),
        "rank_position": nested(item, "author", "rank", "position"),
        "last_visit_time": nested(item, "author", "last_visit_time"),
        "online_status": nested(item, "author", "online_status"),
        "deleted": nested(item, "author", "deleted"),
    }


def extract_images(item):
    """Find images in a post by reading its body HTML.

    This is free -- no extra request. Khoros inlines images as ordinary <img>
    tags, and about 9 in 10 posts with images have them inline. The bulk
    `images` collection is not a usable alternative: it truncates arbitrarily
    and different sort orders return disjoint sets.
    """
    message_uid = as_int(item.get("id"))
    rows = []
    for position, url in enumerate(IMG_SRC.findall(item.get("body") or "")):
        found = IMAGE_ID.search(url)
        rows.append(
            {
                "message_uid": message_uid,
                "position": position,
                "image_id": found.group(1) if found else None,
                "url": url,
                "source": "body_html",
            }
        )
    return rows


def write_ndjson(path, rows, private=False):
    """Write rows as newline-delimited JSON, replacing whatever was there.

    Goes via a .partial and renames, so a crash cannot leave a half-written
    file in place.

    private=True makes the file readable only by its owner. Set it for anything
    holding email addresses. The permissions are part of the open call rather
    than a chmod afterwards, so there is no instant at which another user could
    open the file -- not even an empty one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(path.suffix + ".partial")

    # A leftover partial from a crashed run would keep its old permissions,
    # because the mode below only applies to a file being created. Remove it so
    # the open really does create.
    partial.unlink(missing_ok=True)

    # umask can only clear permission bits, never add them, so 0o600 cannot come
    # out looser than asked. 0o666 lands at the usual 0o644 for everything else.
    descriptor = os.open(
        partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o666
    )

    with os.fdopen(descriptor, "w") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")
    partial.rename(path)
    return len(rows)


def read_ndjson(path):
    if not path.exists():
        return []
    with path.open() as handle:
        return [json.loads(line) for line in handle if line.strip()]


def cmd_fetch_references(client, args):
    """Export the small reference tables: boards and ranks.

    These describe the shape of the community rather than anything that
    happened in it, and between them they run to 40 rows.

    The `nodes` collection is deliberately skipped. It is `boards` plus two rows
    nobody wants -- the community root and an empty test group hub -- describing
    a tree that is flat, because Connect has no categories. Its IDs don't even
    match: a board is `board:ideas` there but `ideas` in `boards`, which is the
    form messages reference.
    """
    out = Path(args.out) / "references"

    specs = [
        (
            "boards",
            "SELECT id, title, short_title, description, conversation_style, "
            "creation_date, views, position, depth, hidden, language, rating, "
            "allowed_labels, require_thread_root_label, comments_enabled, view_href "
            "FROM boards LIMIT 500",
        ),
        (
            "ranks",
            "SELECT id, name, position, bold, color, rank_status, formula_enabled "
            "FROM ranks LIMIT 500",
        ),
    ]

    for name, liql in specs:
        items = client.query(liql).get("items", [])
        for row in items:
            row.pop("type", None)
        write_ndjson(out / f"{name}.ndjson", items)
        print(f"{name}: {len(items)} rows")


def cmd_fetch_messages(client, args):
    """Sweep every board by cursor, writing one file per page."""
    root = Path(args.out)
    select_clause = ", ".join(MESSAGE_FIELDS)
    authors = {}
    grand_total = 0

    for board in args.board:
        board_dir = root / "messages" / board
        board_dir.mkdir(parents=True, exist_ok=True)
        state_path = board_dir / "_cursor.json"
        state = json.loads(state_path.read_text()) if state_path.exists() else {}
        # Authors are kept per board so a skipped board still contributes its
        # authors. The message rows only carry author_uid and login, not the rank
        # and visit fields, so they can't be rebuilt from the pages afterwards.
        board_authors_path = root / "derived" / f"message_authors_{board}.ndjson"
        board_authors = {a["user_uid"]: a for a in read_ndjson(board_authors_path)}

        if state.get("done"):
            print(f"{board}: already complete ({state.get('rows', 0)} rows)")
            grand_total += state.get("rows", 0)
            if not board_authors:
                # Authors can't be rebuilt from the message pages -- those only
                # carry author_uid and login, not rank or visit times.
                print(
                    f"  warning: no {board_authors_path.name}; delete "
                    f"{state_path} and re-run to recover this board's authors",
                    file=sys.stderr,
                )
            authors.update(board_authors)
            continue

        page_num = state.get("pages", 0)
        rows_total = state.get("rows", 0)
        cursor = state.get("cursor")
        liql = (
            f"SELECT {select_clause} FROM messages "
            f"WHERE board.id = '{board}' ORDER BY post_time ASC LIMIT {LIQL_LIMIT}"
        )

        if cursor:
            print(f"{board}: resuming from page {page_num + 1}")

        try:
            while True:
                items, cursor = client.page(liql, cursor)
                page_num += 1

                messages, images = [], []
                for item in items:
                    messages.append(flatten_message(item))
                    images.extend(extract_images(item))
                    author = extract_author(item)
                    if author:
                        board_authors[author["user_uid"]] = author

                write_ndjson(board_dir / f"page_{page_num:05d}.ndjson", messages)
                if images:
                    write_ndjson(board_dir / f"images_{page_num:05d}.ndjson", images)
                # Rewrite alongside the checkpoint so a resume never loses authors.
                write_ndjson(board_authors_path, list(board_authors.values()))
                rows_total += len(messages)

                # Checkpoint after the page lands, so a resume never skips one.
                state_path.write_text(
                    json.dumps(
                        {
                            "cursor": cursor,
                            "pages": page_num,
                            "rows": rows_total,
                            "done": not cursor,
                        }
                    )
                )
                print(f"  {board} page {page_num:>3}: {len(items):>5} rows ({rows_total} total)")

                # Only a missing cursor means the end. A short page does not.
                if not cursor:
                    break
                time.sleep(REQUEST_PAUSE)

        except (KhorosError, requests.RequestException) as exc:
            print(f"FAILED on {board} page {page_num + 1}: {exc}", file=sys.stderr)
            print("  rerun to resume from the last checkpoint", file=sys.stderr)
            raise SystemExit(1)

        authors.update(board_authors)
        grand_total += rows_total
        print(f"{board}: {rows_total} messages")

    # Merge every per-board author file on disk, not just this run's boards, so
    # fetching one board at a time still yields a complete authors table.
    for path in sorted((root / "derived").glob("message_authors_*.ndjson")):
        for author in read_ndjson(path):
            authors.setdefault(author["user_uid"], author)
    write_ndjson(root / "derived" / "message_authors.ndjson", list(authors.values()))
    print(f"\n{grand_total} messages, {len(authors)} distinct authors -> {root}")
    print("note: count(*) reports ~782 more messages than a sweep can reach")
    print("      (depth-less rows, almost certainly image comments)")


def read_ndjson_dir(directory):
    rows = []
    for path in sorted(directory.glob("page_*.ndjson")):
        rows.extend(read_ndjson(path))
    return rows


def khoros_inline_ids(board_dir):
    """What each message's body HTML already gave us, per message.

    Returns {message_uid: {"known": set_of_khoros_image_ids, "next": position}}.

    Only images with an image_id go in "known". A body can also link images
    hosted elsewhere -- imgur, github and so on -- and those aren't in the
    images collection, so counting them would hide a genuine shortfall.

    "next" is a different count: the position the API pass should start
    numbering from. It counts every inline image, external ones included,
    because they all occupy a position.
    """
    seen = {}
    for path in sorted(board_dir.glob("images_*.ndjson")):
        for row in read_ndjson(path):
            entry = seen.setdefault(row["message_uid"], {"known": set(), "next": 0})
            if row.get("image_id"):
                entry["known"].add(row["image_id"])
            entry["next"] = max(entry["next"], row["position"] + 1)
    return seen


def all_messages(root):
    """Every message row the sweep wrote, across all boards."""
    messages_dir = root / "messages"
    if not messages_dir.exists():
        raise SystemExit("run `fetch-messages` first")
    for board_dir in sorted(messages_dir.iterdir()):
        if board_dir.is_dir():
            yield from read_ndjson_dir(board_dir)


def fetch_per_message(
    client,
    root,
    count_field,
    collection,
    build_row,
    out_name,
    batch=100,
    filter_column="messages.id",
):
    """Query one collection per message, for messages that have any.

    The sweep counted labels, tags and images on every message, so we can skip
    the ones with none -- usually the overwhelming majority. Drive off those
    counts rather than off is_topic. Labels and tags sit mostly on thread
    openers, but roughly a tenth of each is on a reply, so filtering to topics
    silently drops them.

    Results are saved every `batch` messages alongside the list of messages
    already done, so an interrupted run resumes instead of starting over. These
    runs take an hour or more; losing all of it to one failure at the end is not
    an acceptable way to spend an afternoon.

    filter_column is not a nicety: labels, tags and images filter on
    messages.id, but kudos only accepts message.id, and the wrong one fails
    every request with "Invalid query syntax".
    """
    out_path = root / "enrich" / out_name
    state_path = root / "enrich" / f"_{out_path.stem}_done.json"

    done = set(json.loads(state_path.read_text())) if state_path.exists() else set()
    rows = read_ndjson(out_path) if done else []

    todo = [r["message_uid"] for r in all_messages(root) if r.get(count_field)]
    remaining = [uid for uid in todo if uid not in done]

    print(f"{len(todo)} messages have {collection}", end="")
    print(f", {len(done)} already fetched, {len(remaining)} to go" if done else "")

    def save():
        write_ndjson(out_path, rows)
        state_path.write_text(json.dumps(sorted(done)))

    for index, uid in enumerate(remaining, 1):
        # LIMIT is not optional. Without one LiQL quietly returns 25 rows and a
        # cursor, so a message with 79 tags silently yields 25 of them.
        liql = f"SELECT * FROM {collection} WHERE {filter_column} = '{uid}' LIMIT {LIQL_LIMIT}"
        # And LIMIT caps at 1000, so follow the cursor. Labels and tags never
        # reach that, but kudos do -- a few messages carry over 4,000.
        cursor = None
        while True:
            items, cursor = client.page(liql, cursor)
            rows.extend(build_row(uid, item) for item in items)
            if not cursor:
                break
            time.sleep(REQUEST_PAUSE)
        done.add(uid)
        if index % batch == 0:
            save()
            print(f"  {index}/{len(remaining)} messages ({len(rows)} {collection})")
        time.sleep(REQUEST_PAUSE)

    save()
    print(f"{len(rows)} {collection} written")


def cmd_fetch_labels(client, args):
    """Fetch the curated labels on each message that carries any."""
    fetch_per_message(
        client,
        Path(args.out),
        "label_count",
        "labels",
        lambda uid, item: {"message_uid": uid, "label": item.get("text")},
        "message_labels.ndjson",
    )


def cmd_fetch_tags(client, args):
    """Fetch the free-text tags on each message that carries any."""
    fetch_per_message(
        client,
        Path(args.out),
        "tag_count",
        "tags",
        lambda uid, item: {
            "message_uid": uid,
            "tag_id": as_int(item.get("id")),
            "tag": item.get("text"),
        },
        "message_tags.ndjson",
    )


def cmd_fetch_kudos(client, args):
    """Fetch who gave each kudo, for every message that has any.

    By far the slowest step: about 26,600 requests against the default boards,
    producing some 187,000 rows. Everything else in enrich/ is an order of
    magnitude smaller.

    The larger batch is deliberate. save() rewrites the whole file, so
    checkpointing every 100 messages would rewrite a thirty-megabyte file
    hundreds of times. 500 risks about four minutes of work on a failure, which
    is the better trade at this size.
    """
    fetch_per_message(
        client,
        Path(args.out),
        "kudos_weight",
        "kudos",
        lambda uid, item: {
            "message_uid": uid,
            "kudo_id": as_int(item.get("id")),
            "user_uid": as_int(nested(item, "user", "id")),
            "user_login": nested(item, "user", "login"),
            "kudo_time": item.get("time"),
            "weight": as_int(item.get("weight")),
        },
        "message_kudos.ndjson",
        batch=500,
        filter_column="message.id",
    )


def recover_missing_images(client, root):
    """Find images attached to a post but never mentioned in its body HTML.

    Rare -- about 37 messages community-wide -- and image_count tells us exactly
    which ones, so this costs a request each rather than one per message.
    """
    need = []
    messages_dir = root / "messages"
    for board_dir in sorted(messages_dir.iterdir()):
        if not board_dir.is_dir():
            continue
        inline = khoros_inline_ids(board_dir)
        for row in read_ndjson_dir(board_dir):
            entry = inline.get(row["message_uid"], {"known": set(), "next": 0})
            if (row.get("image_count") or 0) > len(entry["known"]):
                need.append((row["message_uid"], entry))

    print(f"{len(need)} messages have images missing from their body HTML")
    rows = []
    for index, (uid, entry) in enumerate(need, 1):
        # LIMIT is not optional -- LiQL defaults to 25 rows without one.
        data = client.query(f"SELECT * FROM images WHERE messages.id = '{uid}' LIMIT {LIQL_LIMIT}")
        # Carry on numbering from the last inline image. Restarting at zero
        # gives two rows the same (message_uid, position), which BigQuery
        # tolerates but which is wrong -- and is a lost row anywhere that pair
        # is treated as a key, as it is in the Fivetran connector.
        position = entry["next"]
        for item in data.get("items", []):
            # The API returns every image on the message, including any the body
            # already gave us. Keep only the ones we're missing.
            if item.get("id") in entry["known"]:
                continue
            rows.append(
                {
                    "message_uid": uid,
                    "position": position,
                    "image_id": item.get("id"),
                    "url": item.get("original_href"),
                    "source": "images_api",
                }
            )
            position += 1
        if index % 100 == 0:
            print(f"  {index}/{len(need)} messages ({len(rows)} images)")
        time.sleep(REQUEST_PAUSE)

    write_ndjson(root / "enrich" / "message_images_api.ndjson", rows)
    print(f"{len(rows)} images recovered from the API")


def collect_image_ids(root):
    """Every Khoros-hosted image in the export, deduplicated.

    Images hosted elsewhere (imgur, github and so on) come through with no
    image_id and are skipped -- they aren't our content to re-host, and they're
    the ones most likely to be dead links already.
    """
    seen = {}
    sources = list((root / "messages").glob("*/images_*.ndjson"))
    recovered = root / "enrich" / "message_images_api.ndjson"
    if recovered.exists():
        sources.append(recovered)

    for path in sources:
        for row in read_ndjson(path):
            if row.get("image_id"):
                seen.setdefault(row["image_id"], row["message_uid"])
    return seen


def download_image(session, domain, image_id, variant, out_dir):
    """Fetch one variant. Returns a row, or None if it was already on disk."""
    url = IMAGE_URL.format(domain=domain, image_id=image_id, variant=variant)

    # Resume: anything already downloaded is left alone.
    existing = list(out_dir.glob(f"{image_id}.*"))
    if existing and existing[0].stat().st_size > 0:
        return None

    for attempt in range(MAX_RETRIES):
        try:
            response = session.get(url, timeout=90)
        except requests.RequestException as exc:
            # One timeout among 14,000 downloads should cost a retry, not the run.
            wait = 2**attempt
            print(f"  {type(exc).__name__} on {image_id}, waiting {wait}s", file=sys.stderr)
            time.sleep(wait)
            continue

        if response.status_code == 429 or response.status_code >= 500:
            wait = backoff_seconds(response, attempt)
            print(
                f"  HTTP {response.status_code} on {image_id}, waiting {wait:g}s", file=sys.stderr
            )
            time.sleep(wait)
            continue
        response.raise_for_status()

        content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
        target = out_dir / f"{image_id}{IMAGE_EXTENSIONS.get(content_type, '.bin')}"
        target.write_bytes(response.content)
        return {
            "image_id": image_id,
            "variant": variant,
            "filename": target.name,
            "bytes": len(response.content),
            "content_type": content_type,
            "source_url": url,
        }

    raise KhorosError(f"could not download {image_id} ({variant})")


def cmd_fetch_images(client, args):
    """Download image files so they can be re-hosted somewhere we control."""
    root = Path(args.out)
    domain = os.environ.get("KHOROS_DOMAIN", "connect.mozilla.org")

    # Catch the stragglers first, so their IDs are included in the download.
    recover_missing_images(client, root)

    images = collect_image_ids(root)
    if not images:
        raise SystemExit("no images found -- run `fetch-messages` first")

    jobs = [(iid, v) for iid in sorted(images) for v in IMAGE_VARIANTS]
    print(f"{len(images)} images x {len(IMAGE_VARIANTS)} variants = {len(jobs)} downloads")

    for variant in IMAGE_VARIANTS:
        (root / "images" / variant).mkdir(parents=True, exist_ok=True)

    # One session per worker thread; requests sessions aren't meant to be shared.
    local = threading.local()

    def fetch(job):
        image_id, variant = job
        if not hasattr(local, "session"):
            local.session = requests.Session()
        return download_image(local.session, domain, image_id, variant, root / "images" / variant)

    rows, skipped, done = [], 0, 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for result in pool.map(fetch, jobs):
            done += 1
            if result is None:
                skipped += 1
            else:
                rows.append(result)
            if done % 500 == 0:
                print(f"  {done}/{len(jobs)} ({len(rows)} fetched, {skipped} already present)")

    # Existing rows are kept so a resumed run doesn't lose earlier records.
    # gcs_uri is filled in later by `load`, which is where the bucket is known.
    manifest = root / "derived" / "image_files.ndjson"
    by_key = {(r["image_id"], r["variant"]): r for r in read_ndjson(manifest)}
    for row in rows:
        by_key[(row["image_id"], row["variant"])] = row

    write_ndjson(manifest, list(by_key.values()))
    total = sum(r["bytes"] for r in by_key.values())
    print(f"\n{len(rows)} downloaded, {skipped} already present")
    print(f"{len(by_key)} files, {total / 1024 / 1024:.0f} MB in {root / 'images'}")


SCHEMAS = {
    "messages": [
        ("message_uid", "INTEGER", "REQUIRED"),
        ("conversation_uid", "INTEGER"),
        ("parent_message_uid", "INTEGER"),
        ("topic_message_uid", "INTEGER"),
        ("depth", "INTEGER"),
        ("is_topic", "BOOLEAN"),
        ("is_image_comment", "BOOLEAN"),
        ("board_slug", "STRING"),
        ("message_type", "STRING"),
        ("href", "STRING"),
        ("view_href", "STRING"),
        ("subject", "STRING"),
        ("body_html", "STRING"),
        ("body_chars", "INTEGER"),
        ("teaser", "STRING"),
        ("search_snippet", "STRING"),
        ("language", "STRING"),
        ("post_time", "TIMESTAMP"),
        ("last_publish_time", "TIMESTAMP"),
        ("thread_style", "STRING"),
        ("thread_messages_count", "INTEGER"),
        ("thread_solved", "BOOLEAN"),
        ("thread_last_post_time", "TIMESTAMP"),
        ("author_uid", "INTEGER"),
        ("author_login", "STRING"),
        ("revision_id", "STRING"),
        ("revision_num", "INTEGER"),
        ("last_edit_time", "TIMESTAMP"),
        ("last_edit_author_login", "STRING"),
        ("status_key", "STRING"),
        ("status_name", "STRING"),
        ("status_completed", "BOOLEAN"),
        ("moderation_status", "STRING"),
        ("is_solution", "BOOLEAN"),
        ("can_accept_solution", "BOOLEAN"),
        ("read_only", "BOOLEAN"),
        ("edit_frozen", "BOOLEAN"),
        ("is_promoted", "BOOLEAN"),
        ("placeholder", "BOOLEAN"),
        ("excluded_from_kudos_leaderboards", "BOOLEAN"),
        ("popularity", "FLOAT"),
        ("views", "INTEGER"),
        ("kudos_weight", "INTEGER"),
        ("reply_count", "INTEGER"),
        ("label_count", "INTEGER"),
        ("tag_count", "INTEGER"),
        ("image_count", "INTEGER"),
    ],
    "message_images": [
        ("message_uid", "INTEGER", "REQUIRED"),
        ("position", "INTEGER"),
        ("image_id", "STRING"),
        ("url", "STRING"),
        ("source", "STRING"),
    ],
    # Everyone we have seen, whether they posted or only voted. The rank, visit
    # and status columns come from a message's author record, so they are null
    # for anyone who only ever gave a kudo.
    "users": [
        ("user_uid", "INTEGER", "REQUIRED"),
        ("login", "STRING"),
        ("view_href", "STRING"),
        ("rank_id", "INTEGER"),
        ("rank_name", "STRING"),
        ("rank_position", "INTEGER"),
        ("last_visit_time", "TIMESTAMP"),
        ("online_status", "STRING"),
        ("deleted", "BOOLEAN"),
        ("posted", "BOOLEAN"),
        ("voted", "BOOLEAN"),
        # From the users sweep, so null unless fetch-users ran with a key.
        # sso_identifier is the FxA UID when sso_connection is
        # oauth2|firefoxaccounts, which is what joins to SUMO's Profile.fxa_uid.
        ("email", "STRING"),
        ("sso_id", "STRING"),
        ("sso_connection", "STRING"),
        ("sso_identifier", "STRING"),
    ],
    "message_labels": [
        ("message_uid", "INTEGER", "REQUIRED"),
        ("label", "STRING"),
    ],
    "message_tags": [
        ("message_uid", "INTEGER", "REQUIRED"),
        ("tag_id", "INTEGER"),
        ("tag", "STRING"),
    ],
    "message_kudos": [
        ("message_uid", "INTEGER", "REQUIRED"),
        ("kudo_id", "INTEGER"),
        ("user_uid", "INTEGER"),
        ("user_login", "STRING"),
        ("kudo_time", "TIMESTAMP"),
        ("weight", "INTEGER"),
    ],
    "image_files": [
        ("image_id", "STRING", "REQUIRED"),
        ("variant", "STRING"),
        ("filename", "STRING"),
        ("bytes", "INTEGER"),
        ("content_type", "STRING"),
        ("source_url", "STRING"),
        ("gcs_uri", "STRING"),
    ],
}


def directory_size(path):
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def cmd_clean(_client, args):
    """Delete parts of the export so the next run fetches them again.

    Messages and the label/tag data always go together. The enrich state records
    message IDs, so keeping it against a re-swept messages directory would leave
    it pointing at rows that may no longer exist.

    Images are kept unless you ask otherwise. They take half an hour to pull, and
    fetch-images skips anything already on disk, so hanging on to them makes a
    refresh much cheaper.
    """
    root = Path(args.out)
    if not root.exists():
        raise SystemExit(f"{root} does not exist")

    # --images means "the expensive stuff too", so it takes the whole directory.
    # Sparing references/ and derived/ would save seconds, not minutes.
    targets = [root] if args.images else [root / "messages", root / "enrich"]

    targets = [t for t in targets if t.exists()]
    if not targets:
        print("nothing to clean")
        return

    print("about to delete:")
    for target in targets:
        print(f"  {target}  ({directory_size(target) / 1024 / 1024:.0f} MB)")

    if not args.yes:
        if input("type 'yes' to continue: ").strip().lower() != "yes":
            raise SystemExit("cancelled")

    for target in targets:
        shutil.rmtree(target)
        print(f"removed {target}")


def ensure_dataset():
    """Create the dataset if it isn't there. Harmless when it already exists."""
    subprocess.run(
        ["bq", f"--project_id={BQ_PROJECT}", "mk", "--force", "--dataset", BQ_DATASET],
        check=True,
    )


def concat(files, target):
    """Join the page files into one, because bq load takes a single local file.

    No wildcards, no comma-separated lists -- that only works for files already
    in Cloud Storage. The whole messages export is around 180 MB, well within
    what one upload handles.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = 0
    with target.open("w") as out:
        for path in files:
            with path.open() as handle:
                for line in handle:
                    if line.strip():
                        out.write(line)
                        rows += 1
    return rows


def bq_load(table, files, out_dir, extra_flags=()):
    """Load NDJSON into BigQuery with an explicit schema.

    Not --autodetect: it guesses from the first rows and mistypes any column
    whose early values happen to be null.
    """
    if not files:
        print(f"{table}: nothing to load")
        return

    schema = [
        {"name": n, "type": t, "mode": (m[0] if m else "NULLABLE")} for n, t, *m in SCHEMAS[table]
    ]
    schema_path = out_dir / "_load" / f"schema_{table}.json"
    schema_path.parent.mkdir(parents=True, exist_ok=True)
    schema_path.write_text(json.dumps(schema, indent=2))

    combined = out_dir / "_load" / f"{table}.ndjson"
    rows = concat(files, combined)

    subprocess.run(
        [
            "bq",
            f"--project_id={BQ_PROJECT}",
            "load",
            "--source_format=NEWLINE_DELIMITED_JSON",
            "--replace",
            f"--schema={schema_path}",
            *extra_flags,
            f"{BQ_DATASET}.{table}",
            str(combined),
        ],
        check=True,
    )
    print(f"{table}: loaded {rows} rows from {len(files)} file(s)")


def upload_images(root, bucket):
    """Copy the image files into a bucket and record where each one landed.

    The bucket has to exist already -- see check_bucket for why we don't make it.
    """
    local = root / "images"
    if not local.exists():
        print("no image files to upload; run fetch-images first")
        return

    check_bucket(bucket)
    print(f"uploading {local} to {bucket}")
    subprocess.run(
        ["gcloud", "storage", "rsync", "--recursive", str(local), bucket],
        check=True,
    )

    # Stamp the destination onto the manifest before it goes into BigQuery.
    manifest = root / "derived" / "image_files.ndjson"
    rows = read_ndjson(manifest)
    prefix = bucket.rstrip("/")
    for row in rows:
        row["gcs_uri"] = f"{prefix}/{row['variant']}/{row['filename']}"
    write_ndjson(manifest, rows)
    print(f"uploaded {len(rows)} files")


def preflight(args, domain):
    """Check everything the run depends on before spending hours on it.

    Three things: Khoros answers, BigQuery is reachable, and the bucket exists.
    All of them take about a second, and any of them can waste your afternoon.

    `load` runs last, so a stale gcloud token would otherwise surface after
    three hours of fetching. And a mistyped domain looks like a network failure
    to the retry logic, which would patiently back off for four minutes before
    giving up -- so this asks once, directly, with no retries.
    """
    print("checking access before the long part...")

    try:
        response = requests.get(
            f"https://{domain}/api/2.0/search",
            params={"q": "SELECT id FROM boards LIMIT 1"},
            headers={"Accept": "application/json", API_TOKEN_HEADER: get_api_token()},
            timeout=30,
        )
        raise_if_blocked(response)
        response.raise_for_status()
        if response.json().get("status") != "success":
            raise KhorosError(response.json().get("message"))
    except (requests.RequestException, KhorosError, ValueError) as exc:
        raise SystemExit(f"cannot reach the Khoros API at {domain}: {exc}")

    result = subprocess.run(
        ["bq", f"--project_id={BQ_PROJECT}", "ls", "--max_results=1"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(
            f"cannot reach BigQuery in {BQ_PROJECT}. Try:\n"
            f"  gcloud auth login\n\n"
            f"{result.stderr.strip()[:400]}"
        )

    if args.bucket and not args.no_bucket:
        check_bucket(args.bucket)

    print("  Khoros, BigQuery and the bucket are all reachable\n")


def check_bucket(bucket):
    """Fail early with a usable message if the bucket isn't there.

    Deliberately not created for you. Unlike a BigQuery dataset, a bucket name is
    unique across the whole of Google Cloud and carries choices -- location,
    storage class, public access, retention -- that usually belong to whoever
    owns the infrastructure, not to an export script.
    """
    name = bucket.split("/")[2] if bucket.startswith("gs://") else bucket
    result = subprocess.run(
        ["gcloud", "storage", "buckets", "describe", f"gs://{name}", "--format=value(name)"],
        capture_output=True,
        text=True,
        # We want the return code, not an exception -- a failure here means the
        # bucket is missing, which we report with instructions rather than raise.
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(
            f"bucket gs://{name} not found (or no access).\n"
            f"Create it with something like:\n"
            f"  gcloud storage buckets create gs://{name} \\\n"
            f"      --project={BQ_PROJECT} --location=US \\\n"
            f"      --uniform-bucket-level-access"
        )


# Proven to work as one SELECT against the live users collection. A single bad
# field rejects the whole query with no clue which one, so test any addition on
# its own before adding it here.
USER_FIELDS = ["id", "login", "email", "sso_id"]


def split_sso(sso_id):
    """Split an Auth0 id into its connection and the identifier it carries.

    They look like <connection>|<provider>|<identifier>, and the last segment
    is the part worth keeping:

        oauth2|firefoxaccounts|4eda450c...  ->  the suffix is the FxA UID,
                                                which matches SUMO's fxa_uid
        google-oauth2|100214065820201232677 ->  a Google id, no use to SUMO

    Returns (connection, identifier), or (None, None) if there is nothing to
    split.
    """
    if not sso_id or "|" not in sso_id:
        return None, None
    parts = sso_id.split("|")
    return "|".join(parts[:-1]), parts[-1]


def cmd_fetch_users(client, args):
    """Sweep every registered account for its email and sso_id.

    Needs an account -- set KHOROS_USER and KHOROS_PASSWORD, or
    KHOROS_SESSION_KEY. Anonymous callers get an empty list instead of an
    error, which is why the first empty page is treated as a failure rather
    than as "no users".

    All of them, not just the people who posted or voted: about 117,000
    accounts over roughly 117 requests, a couple of minutes. The cursor walks
    newest first.

    The file holds real email addresses, so it is written owner-only.
    """
    root = Path(args.out)
    rows, cursor, pages = [], None, 0
    liql = f"SELECT {', '.join(USER_FIELDS)} FROM users LIMIT {LIQL_LIMIT}"
    print("sweeping every registered account")

    while True:
        items, cursor = client.page(liql, cursor)
        pages += 1
        if pages == 1 and not items:
            raise SystemExit(
                "users returned nothing. Anonymous callers get an empty list "
                "instead of an error, so check KHOROS_USER and KHOROS_PASSWORD."
            )
        for item in items:
            uid = as_int(item.get("id"))
            if uid is None:
                continue
            connection, identifier = split_sso(item.get("sso_id"))
            rows.append(
                {
                    "user_uid": uid,
                    "login": item.get("login"),
                    "email": item.get("email"),
                    "sso_id": item.get("sso_id"),
                    "sso_connection": connection,
                    "sso_identifier": identifier,
                }
            )
        if pages % 20 == 0:
            print(f"  {len(rows)} accounts")
        if not cursor:
            break
        time.sleep(REQUEST_PAUSE)

    out_path = root / "derived" / "connect_users.ndjson"
    write_ndjson(out_path, rows, private=True)
    print(f"{len(rows)} accounts written to {out_path} (owner-only)")


def derive_users(root):
    """Build one row per person, from the roster plus what each of them did.

    Three sources, in order of breadth. fetch-users gives the full roster, every
    registered account, with email and sso_id. Messages add the author details
    -- rank, last visit, online status -- which the roster does not carry. Kudos
    say who voted.

    Without a roster on disk we fall back to the people who left a trace, which
    is all an anonymous export can see. Anyone registered but silent is then
    missing entirely, rather than present with posted and voted false.

    Returns the path written, or None if there is nothing to write.
    """
    roster_path = root / "derived" / "connect_users.ndjson"
    authors_path = root / "derived" / "message_authors.ndjson"
    kudos_path = root / "enrich" / "message_kudos.ndjson"

    people = {}
    for row in read_ndjson(roster_path) if roster_path.exists() else []:
        people[row["user_uid"]] = {**row, "posted": False, "voted": False}
    on_roster = len(people)
    if not on_roster:
        print("users: no roster on disk, so email and sso_id are left null")

    # Posts fill in the fields only a message's author record carries.
    posted = 0
    for author in read_ndjson(authors_path) if authors_path.exists() else []:
        person = people.setdefault(
            author["user_uid"], {"user_uid": author["user_uid"], "voted": False}
        )
        person.update({k: v for k, v in author.items() if v is not None})
        person["posted"] = True
        posted += 1

    if kudos_path.exists():
        for kudo in read_ndjson(kudos_path):
            uid = kudo.get("user_uid")
            if uid is None:
                continue
            person = people.setdefault(
                uid, {"user_uid": uid, "login": kudo.get("user_login"), "posted": False}
            )
            person["voted"] = True
    else:
        # Without the kudos file we cannot tell a non-voter from an unknown, so
        # say nothing rather than claim everyone abstained.
        for person in people.values():
            person["voted"] = None
        print("users: no kudos file, so `voted` is left null")

    voted = sum(1 for p in people.values() if p.get("voted"))
    print(f"users: {on_roster} on the roster, {posted} posted, {voted} voted")

    if not people:
        return None

    out_path = root / "derived" / "users.ndjson"
    # Carries the same email addresses as the roster, so lock it down too.
    write_ndjson(out_path, list(people.values()), private=True)
    silent = sum(1 for p in people.values() if not p.get("posted") and not p.get("voted"))
    print(f"users: {len(people)} written, {silent} of whom never posted or voted")
    return out_path


def cmd_load(_client, args):
    root = Path(args.out)
    messages_dir = root / "messages"
    ensure_dataset()
    if args.bucket and not args.no_bucket:
        upload_images(root, args.bucket)

    message_files, image_files = [], []
    if messages_dir.exists():
        for board_dir in sorted(messages_dir.iterdir()):
            if board_dir.is_dir():
                message_files.extend(sorted(board_dir.glob("page_*.ndjson")))
                image_files.extend(sorted(board_dir.glob("images_*.ndjson")))

    bq_load(
        "messages",
        message_files,
        root,
        (
            # Clustering on the join keys keeps thread queries cheap.
            "--clustering_fields=conversation_uid,message_uid",
            "--time_partitioning_field=post_time",
            "--time_partitioning_type=MONTH",
        ),
    )
    # Images come from two places: the body HTML during the sweep, and the API
    # for the handful of posts whose body didn't mention them.
    recovered = root / "enrich" / "message_images_api.ndjson"
    if recovered.exists():
        image_files.append(recovered)
    bq_load("message_images", image_files, root)
    users_file = derive_users(root)
    bq_load("users", [users_file] if users_file else [], root)
    manifest = root / "derived" / "image_files.ndjson"
    bq_load("image_files", [manifest] if manifest.exists() else [], root)
    for table in ("message_labels", "message_tags", "message_kudos"):
        path = root / "enrich" / f"{table}.ndjson"
        bq_load(table, [path] if path.exists() else [], root)

    # The reference tables are tiny; autodetect is fine and saves three schemas.
    for name in ("boards", "ranks"):
        path = root / "references" / f"{name}.ndjson"
        if path.exists():
            subprocess.run(
                [
                    "bq",
                    f"--project_id={BQ_PROJECT}",
                    "load",
                    "--source_format=NEWLINE_DELIMITED_JSON",
                    "--replace",
                    "--autodetect",
                    f"{BQ_DATASET}.{name}",
                    str(path),
                ],
                check=True,
            )
            print(f"{name}: loaded")


def cmd_refresh(client, args):
    """Do the whole thing: clear the old data, fetch it all, load it.

    This is the command to use. Running the six steps by hand works, but it has
    one nasty edge: every fetch step skips whatever it already has, so if you
    forget to clean first, the whole run finishes in seconds, reports success,
    and picks up nothing new. There is no warning. Starting clean is the only way
    to see new and edited posts, because Khoros cannot tell us what changed.

    Images are deliberately kept. They are named by content, the image step
    skips anything already on disk, and re-downloading 2 GB you already have
    wastes half an hour. New images are still picked up.

    If a step fails, run again with --resume. That skips the clean, so finished
    steps are left alone and the unfinished one carries on from its last
    checkpoint. Without --resume you would throw that progress away.
    """
    steps = [
        ("references (boards, ranks)", cmd_fetch_references),
        ("messages", cmd_fetch_messages),
        ("labels", cmd_fetch_labels),
        ("tags", cmd_fetch_tags),
        ("kudos", cmd_fetch_kudos),
        ("images", cmd_fetch_images),
        ("load into BigQuery and GCS", cmd_load),
    ]

    # The users sweep needs an account. Skipping it loudly beats failing the
    # whole run, because everything else works fine anonymously -- you just get
    # a users table with no email and no sso_id.
    if client.authenticated:
        steps.insert(5, ("users (email and sso_id)", cmd_fetch_users))
    else:
        print("not signed in, so skipping the users sweep.")
        print("set KHOROS_USER and KHOROS_PASSWORD to get email and sso_id.\n")

    started = time.monotonic()
    preflight(args, os.environ.get("KHOROS_DOMAIN", "connect.mozilla.org"))

    root = Path(args.out)
    if args.resume:
        print("carrying on from where the last run stopped\n")
    elif root.exists():
        # Clear the messages and taxonomy, keep the images.
        args.images = False
        args.yes = True
        cmd_clean(client, args)
        print()

    for number, (label, step) in enumerate(steps, 1):
        minutes = (time.monotonic() - started) / 60
        print(f"\n=== step {number} of {len(steps)}: {label}  [{minutes:.0f} min in] ===")
        try:
            step(client, args)
        except KhorosError, requests.RequestException, subprocess.CalledProcessError, SystemExit:
            minutes = (time.monotonic() - started) / 60
            print(
                f"\nstep {number} of {len(steps)} ({label}) failed after {minutes:.0f} min.\n"
                f"\nYour progress is saved. To carry on without starting over:\n"
                f"\n    uv run scripts/connect_export.py refresh --resume\n"
                f"\nRunning refresh without --resume would clear the finished steps"
                f"\nand fetch everything again.",
                file=sys.stderr,
            )
            raise SystemExit(1)

    print(f"\nrefresh finished in {(time.monotonic() - started) / 60:.0f} min")


def get_api_token():
    """The access token Khoros issued us, which every API call must carry.

    Cloudflare sits in front of Connect and answers an API call without it with
    a 403 bot check, before Khoros ever sees the request. The token says
    nothing about who is calling -- that is the session key's job, see
    get_session_key. Image downloads don't need it.
    """
    # Stripped because requests rejects a header with a stray space, and its
    # error message prints the token.
    token = os.environ.get("KHOROS_API_TOKEN", "").strip()
    if not token:
        raise SystemExit(
            "set KHOROS_API_TOKEN -- Connect turns away API calls without it:\n\n"
            "    export KHOROS_API_TOKEN="
            "$(security find-generic-password -s khoros-connect-api-token -w)"
        )
    return token


def sign_in(domain, login, password, api_token):
    """Trade a username and password for a session key.

    The v2 API has no sign-in endpoint -- this one lives on the older v1 REST
    API, and v1 reads are gated behind the allow_restapi_call_read permission,
    so the account needs it. Two limits worth knowing, both enforced here
    rather than by a confusing API error: the login must be under 15
    characters, and the password 20 or fewer. The API's own message says
    "shorter than 20" but means 21 is the first length it rejects.
    """
    if len(login) >= 15:
        raise SystemExit(f"login must be under 15 characters, got {len(login)}")
    if len(password) > 20:
        raise SystemExit(f"password must be 20 characters or fewer, got {len(password)}")

    response = requests.post(
        f"https://{domain}/restapi/vc/authentication/sessions/login",
        params={"restapi.response_format": "json"},
        data={"user.login": login, "user.password": password},
        headers={API_TOKEN_HEADER: api_token},
        timeout=30,
    )
    raise_if_blocked(response)
    response.raise_for_status()
    body = response.json().get("response", {})
    if body.get("status") != "success":
        error = body.get("error", {})
        raise SystemExit(f"sign-in failed: {error.get('message')} (code {error.get('code')})")

    key = nested(body, "value", "$")
    if not key:
        raise SystemExit(f"signed in but found no session key in: {json.dumps(body)[:300]}")
    return key


def get_session_key(api_token):
    """A session key, or None to call the API anonymously.

    Anonymous covers every public board, which is all the content export needs.
    A key buys the users collection, and with it email and sso_id -- see
    cmd_fetch_users.

    Either set KHOROS_SESSION_KEY directly, or set KHOROS_USER and
    KHOROS_PASSWORD and let the script sign in. Keep the password out of your
    shell history:

        export KHOROS_USER=connectx
        export KHOROS_PASSWORD=$(security find-generic-password -s khoros-connectx -w)
    """
    key = os.environ.get("KHOROS_SESSION_KEY")
    if key:
        return key

    login = os.environ.get("KHOROS_USER")
    password = os.environ.get("KHOROS_PASSWORD")
    if not (login and password):
        return None

    domain = os.environ.get("KHOROS_DOMAIN", "connect.mozilla.org")
    key = sign_in(domain, login, password, api_token)
    print(f"signed in as {login}")
    return key


def main():
    # --out lives on a shared parent so it works after the subcommand, which is
    # where anyone would naturally type it.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--out",
        default=str(DEFAULT_OUT),
        help=f"output directory (default: {DEFAULT_OUT})",
    )

    parser = argparse.ArgumentParser(
        description=__doc__,
        # Keep the docstring's own line breaks instead of reflowing it.
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # First so it shows at the top of --help: it is the one to use.
    refresh = subparsers.add_parser(
        "refresh", parents=[common], help="THE USUAL ONE: clean, fetch everything, load"
    )
    refresh.add_argument(
        "--resume",
        action="store_true",
        help="carry on after a failure instead of starting over",
    )
    refresh.add_argument(
        "--board",
        action="append",
        help=f"board slug, repeatable (default: {', '.join(DEFAULT_BOARDS)})",
    )
    refresh.add_argument(
        "--workers",
        type=int,
        default=DOWNLOAD_WORKERS,
        help=f"parallel image downloads (default: {DOWNLOAD_WORKERS})",
    )
    refresh.add_argument(
        "--bucket",
        default=GCS_BUCKET,
        help=f"gs://bucket/prefix for the image files (default: {GCS_BUCKET})",
    )
    refresh.add_argument("--no-bucket", action="store_true", help="skip uploading the image files")

    subparsers.add_parser("fetch-references", parents=[common], help="boards and ranks")

    messages = subparsers.add_parser(
        "fetch-messages", parents=[common], help="sweep every board for messages"
    )
    messages.add_argument(
        "--board",
        action="append",
        help=f"board slug, repeatable (default: {', '.join(DEFAULT_BOARDS)})",
    )

    subparsers.add_parser("fetch-labels", parents=[common], help="labels per message (slow)")
    subparsers.add_parser("fetch-tags", parents=[common], help="tags per message (slow)")
    subparsers.add_parser(
        "fetch-kudos", parents=[common], help="who gave each kudo (slowest step)"
    )
    subparsers.add_parser(
        "fetch-users", parents=[common], help="email and sso_id (needs an account)"
    )

    images = subparsers.add_parser(
        "fetch-images", parents=[common], help="download the image files"
    )
    images.add_argument(
        "--workers",
        type=int,
        default=DOWNLOAD_WORKERS,
        help=f"parallel image downloads (default: {DOWNLOAD_WORKERS})",
    )

    load = subparsers.add_parser(
        "load", parents=[common], help="upload to BigQuery and, with --bucket, to GCS"
    )
    load.add_argument(
        "--bucket",
        default=GCS_BUCKET,
        help=f"gs://bucket/prefix for the image files, must already exist (default: {GCS_BUCKET})",
    )
    load.add_argument(
        "--no-bucket",
        action="store_true",
        help="load BigQuery only, skipping the image upload",
    )

    clean = subparsers.add_parser(
        "clean", parents=[common], help="delete parts of the export so they refetch"
    )
    clean.add_argument(
        "--images",
        action="store_true",
        help="also delete the 2 GB of downloaded images (half an hour to refetch)",
    )
    clean.add_argument("--yes", action="store_true", help="skip the confirmation prompt")

    args = parser.parse_args()
    if getattr(args, "board", None) is None:
        args.board = DEFAULT_BOARDS
    domain = os.environ.get("KHOROS_DOMAIN", "connect.mozilla.org")

    handlers = {
        "refresh": cmd_refresh,
        "fetch-references": cmd_fetch_references,
        "fetch-messages": cmd_fetch_messages,
        "fetch-labels": cmd_fetch_labels,
        "fetch-tags": cmd_fetch_tags,
        "fetch-kudos": cmd_fetch_kudos,
        "fetch-users": cmd_fetch_users,
        "fetch-images": cmd_fetch_images,
        "load": cmd_load,
        "clean": cmd_clean,
    }
    # `load` only talks to Google and `clean` only touches local files.
    offline = {"load", "clean"}
    client = None
    if args.command not in offline:
        api_token = get_api_token()
        client = KhorosClient(domain, api_token, get_session_key(api_token))

    handlers[args.command](client, args)


if __name__ == "__main__":
    main()
