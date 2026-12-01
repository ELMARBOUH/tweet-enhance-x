import hashlib
import hmac
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests
from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    stream_with_context,
    url_for,
)
from werkzeug.exceptions import HTTPException

from getTweetLink import (
    XError,
    export_links_csv,
    export_links_text,
    get_active_account_info,
    has_runtime_credentials,
    scrape_bookmarks,
)
from storage import (
    acquire_refresh_lock,
    count_bookmarks,
    get_bookmark,
    get_bookmarks,
    get_dashboard_stats,
    get_known_tweet_ids,
    get_latest_fetch_account_key,
    get_meta,
    has_cache,
    has_current_bookmarks,
    is_persistent,
    release_refresh_lock,
    save_bookmarks,
    set_bookmark_favorite,
    set_meta,
    update_bookmark_tags,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("bookmark_atlas")

IS_VERCEL = bool(os.getenv("VERCEL"))
APP_PASSWORD = os.getenv("APP_PASSWORD", "")
ALLOW_PUBLIC = os.getenv("ALLOW_PUBLIC", "").lower() in {"1", "true", "yes"}
VIDEO_MODE = os.getenv("VIDEO_MODE", "redirect" if IS_VERCEL else "proxy").lower()
REFRESH_TIME_BUDGET = float(os.getenv("REFRESH_TIME_BUDGET", "45" if IS_VERCEL else "0"))
LOCK_STALE_SECONDS = 15 * 60
MAX_LIMIT = 2000

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.getenv("SECRET_KEY")
    or (
        hashlib.sha256(f"bookmark-atlas:{APP_PASSWORD}".encode()).hexdigest()
        if APP_PASSWORD
        else os.urandom(16).hex()
    ),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_VERCEL,
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)

MISSING_CREDENTIALS_MESSAGE = (
    "No X credentials are configured yet. "
    "Set X_AUTH_TOKEN, X_CT0, X_TWID, X_CSRF_TOKEN, and optionally X_OWNER_USERNAME "
    "in .env, system environment variables, or Vercel Project Settings."
)
EMPTY_ON_VERCEL_MESSAGE = "No bookmarks stored yet. Click Refresh Bookmarks to fetch them from X."
TEMP_STORAGE_MESSAGE = (
    "Storage is temporary on this deployment, so tags and favorites can be lost. "
    "Set DATABASE_URL (Postgres) to keep them."
)


def utcnow():
    return datetime.now(timezone.utc)


# ------------------------------------------------------------ security

@app.before_request
def guard_request():
    if request.endpoint in {"static", "login"}:
        return None

    if not APP_PASSWORD:
        if IS_VERCEL and not ALLOW_PUBLIC:
            return Response(
                "APP_PASSWORD is not set. Add it in Vercel Project Settings, then redeploy. "
                "(Set ALLOW_PUBLIC=1 only if you really want a public, unprotected site.)",
                status=503,
                mimetype="text/plain",
            )
    elif not session.get("auth"):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "Not logged in."}), 401
        return redirect(url_for("login", next=request.full_path.rstrip("?")))

    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not same_origin():
        return jsonify({"ok": False, "error": "Cross-site request blocked."}), 403
    return None


def same_origin():
    origin = request.headers.get("Origin") or request.headers.get("Referer")
    if not origin:
        return True
    return urlparse(origin).netloc == request.host


@app.after_request
def security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response


def safe_next(target):
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return url_for("index")


@app.route("/login", methods=["GET", "POST"])
def login():
    if not APP_PASSWORD:
        return redirect(url_for("index"))

    error = ""
    if request.method == "POST":
        supplied = request.form.get("password", "")
        if same_origin() and hmac.compare_digest(supplied.encode(), APP_PASSWORD.encode()):
            session.clear()
            session["auth"] = True
            session.permanent = True
            return redirect(safe_next(request.args.get("next", "")))
        time.sleep(1)  # slow down password guessing
        error = "Wrong password."

    return render_template("login.html", error=error), (401 if error else 200)


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login") if APP_PASSWORD else url_for("index"))


# -------------------------------------------------------------- errors

def error_response(exc, status=500):
    """XError messages are written for users; anything else stays in the server log."""
    if isinstance(exc, XError):
        return jsonify({"ok": False, "error": str(exc)}), 502
    logger.error("Unhandled error", exc_info=exc)
    return jsonify({"ok": False, "error": "Something went wrong. Check the server logs."}), status


@app.errorhandler(Exception)
def handle_exception(exc):
    if isinstance(exc, HTTPException):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": exc.description}), exc.code
        return exc
    if request.path.startswith("/api/"):
        return error_response(exc)
    logger.error("Unhandled error", exc_info=exc)
    return Response("Internal server error.", status=500, mimetype="text/plain")


# ------------------------------------------------------------- payloads

def serialize_payload(bookmarks, source, view, message="", total=None):
    stats = get_dashboard_stats()
    if not message and not is_persistent():
        message = TEMP_STORAGE_MESSAGE
    payload = {
        "ok": True,
        "source": source,
        "view": view,
        "account": get_active_account_info(),
        "message": message,
        "bookmarks": bookmarks,
        "stats": {**stats, "loaded_total": len(bookmarks)},
    }
    if total is not None:
        payload["total"] = total
    return payload


# ------------------------------------------------------------- refresh
# Refresh state lives in the database (not in memory) so it is shared across
# serverless instances and survives restarts.

def refresh_is_running(meta=None):
    meta = meta or get_meta(["refresh_lock"])
    lock = meta.get("refresh_lock", "")
    if not lock:
        return False
    try:
        locked_at = datetime.fromisoformat(lock)
    except ValueError:
        return False
    return utcnow() - locked_at < timedelta(seconds=LOCK_STALE_SECONDS)


def begin_refresh():
    now = utcnow()
    stale_before = (now - timedelta(seconds=LOCK_STALE_SECONDS)).isoformat()
    if not acquire_refresh_lock(now.isoformat(), stale_before):
        return False
    set_meta(
        {
            "refresh_started_at": now.isoformat(),
            "refresh_finished_at": "",
            "refresh_error": "",
            "refresh_partial": "0",
            "refresh_account": get_active_account_info()["account_key"],
        }
    )
    return True


def choose_mode(requested):
    if requested in {"full", "incremental"}:
        return requested
    pending_scan = bool(get_meta(["scan_cursor"])["scan_cursor"])
    if IS_VERCEL and has_cache() and not pending_scan:
        return "incremental"
    return "full"


def perform_refresh(mode):
    account_key = get_active_account_info()["account_key"]
    meta = get_meta(["scan_cursor", "scan_started_at", "scan_account"])
    started = utcnow().isoformat()

    resuming = (
        mode == "full"
        and bool(meta["scan_cursor"])
        and meta["scan_account"] == account_key
    )
    cursor = meta["scan_cursor"] if resuming else None
    scan_started_at = meta["scan_started_at"] if resuming else started
    known_ids = get_known_tweet_ids() if mode == "incremental" else None
    deadline = time.monotonic() + REFRESH_TIME_BUDGET if REFRESH_TIME_BUDGET > 0 else None

    result = scrape_bookmarks(known_ids=known_ids, start_cursor=cursor, deadline=deadline)
    bookmarks = result["bookmarks"]

    # Never let an empty or failed response wipe data that is already stored.
    if not bookmarks and not resuming and has_current_bookmarks():
        raise XError(
            "X returned no bookmarks, so your stored bookmarks were left untouched. "
            "Your cookies may have expired."
        )

    save_bookmarks(
        bookmarks,
        result,
        utcnow().isoformat(),
        account_key=account_key,
        scan_started_at=scan_started_at,
        mark_missing=(mode == "full" and result["complete"]),
    )

    if mode == "full":
        if result["complete"]:
            set_meta({"scan_cursor": "", "scan_started_at": "", "scan_account": ""})
        else:
            set_meta(
                {
                    "scan_cursor": result["next_cursor"] or "",
                    "scan_started_at": scan_started_at,
                    "scan_account": account_key,
                }
            )

    return {"complete": result["complete"], "saved": len(bookmarks)}


def refresh_worker(mode):
    """Runs a refresh. The caller must already hold the lock from begin_refresh()."""
    error = ""
    partial = False
    try:
        partial = not perform_refresh(mode)["complete"]
    except XError as exc:
        error = str(exc)
    except Exception:
        logger.exception("Refresh failed")
        error = "Refresh failed unexpectedly. Check the server logs."
    finally:
        set_meta(
            {
                "refresh_finished_at": utcnow().isoformat(),
                "refresh_error": error,
                "refresh_partial": "1" if partial else "0",
            }
        )
        release_refresh_lock()
    return error, partial


PARTIAL_MESSAGE = (
    "Imported part of your bookmarks before the time limit. "
    "Click Refresh Bookmarks again to continue."
)


# --------------------------------------------------------------- pages

def render_page(mode):
    return render_template("index.html", page_mode=mode, auth_enabled=bool(APP_PASSWORD))


@app.get("/")
def index():
    return render_page("dashboard")


@app.get("/all-bookmarks")
def all_bookmarks_page():
    return render_page("all-bookmarks")


@app.get("/favorites")
def favorites_page():
    return render_page("favorites")


# ----------------------------------------------------------------- API

@app.get("/api/bookmarks")
def bookmarks_api():
    try:
        active_account = get_active_account_info()
        cache_exists = has_cache()
        can_refresh = has_runtime_credentials()
        needs_refresh = (not cache_exists) or get_latest_fetch_account_key() != active_account["account_key"]

        if needs_refresh and can_refresh and not IS_VERCEL:
            # Local convenience only. On serverless this would run on every cold start.
            if begin_refresh():
                error, _partial = refresh_worker("full")
                if error:
                    return jsonify({"ok": False, "error": error}), 502
                return jsonify(serialize_payload(get_bookmarks(scope="current"), "live", "current"))

        if not cache_exists:
            message = EMPTY_ON_VERCEL_MESSAGE if can_refresh else MISSING_CREDENTIALS_MESSAGE
            return jsonify(serialize_payload([], "empty", "current", message=message))

        bookmarks = get_bookmarks(scope="current")
        message = "" if can_refresh else (
            "Showing cached data only. Add the X_* credentials in .env or Vercel if you want refreshes to work."
        )
        return jsonify(serialize_payload(bookmarks, "cache", "current", message=message))
    except Exception as exc:
        return error_response(exc)


@app.post("/api/bookmarks/refresh")
def refresh_bookmarks_api():
    if not has_runtime_credentials():
        return jsonify({"ok": False, "error": MISSING_CREDENTIALS_MESSAGE}), 400

    mode = choose_mode(request.args.get("mode", ""))

    try:
        if not begin_refresh():
            return jsonify({"ok": True, "started": False, "running": True, "account": get_active_account_info()})

        if IS_VERCEL:
            # Serverless functions can't keep background threads alive, so run inline.
            error, partial = refresh_worker(mode)
            if error:
                return jsonify({"ok": False, "error": error}), 502
            return jsonify(
                {
                    "ok": True,
                    "started": True,
                    "running": False,
                    "partial": partial,
                    "account": get_active_account_info(),
                }
            )

        threading.Thread(target=refresh_worker, args=(mode,), daemon=True).start()
        return jsonify({"ok": True, "started": True, "running": True, "account": get_active_account_info()})
    except Exception as exc:
        return error_response(exc)


@app.get("/api/bookmarks/refresh-status")
def refresh_bookmarks_status_api():
    try:
        meta = get_meta(
            [
                "refresh_lock",
                "refresh_error",
                "refresh_started_at",
                "refresh_finished_at",
                "refresh_account",
                "refresh_partial",
            ]
        )
        return jsonify(
            {
                "ok": True,
                "running": refresh_is_running(meta),
                "last_error": meta["refresh_error"],
                "partial": meta["refresh_partial"] == "1",
                "message": PARTIAL_MESSAGE if meta["refresh_partial"] == "1" else "",
                "last_started_at": meta["refresh_started_at"] or None,
                "last_finished_at": meta["refresh_finished_at"] or None,
                "last_account_key": meta["refresh_account"],
                "stats": get_dashboard_stats(),
            }
        )
    except Exception as exc:
        return error_response(exc)


ALLOWED_VIDEO_HOSTS = (".twimg.com",)


@app.get("/api/bookmarks/<tweet_id>/video")
def bookmark_video_proxy_api(tweet_id):
    try:
        bookmark = get_bookmark(tweet_id)
    except Exception as exc:
        return error_response(exc)

    if bookmark is None or not bookmark.get("media_video_url"):
        return jsonify({"ok": False, "error": "Video not found."}), 404

    video_url = bookmark["media_video_url"]
    parsed = urlparse(video_url)
    if parsed.scheme != "https" or not (parsed.hostname or "").endswith(ALLOWED_VIDEO_HOSTS):
        return jsonify({"ok": False, "error": "Unsupported video host."}), 400

    if VIDEO_MODE != "proxy":
        return redirect(video_url, code=302)

    upstream_headers = {}
    range_header = request.headers.get("Range")
    if range_header:
        upstream_headers["Range"] = range_header

    try:
        upstream = requests.get(video_url, headers=upstream_headers, stream=True, timeout=(10, 60))
    except requests.RequestException:
        logger.warning("Video fetch failed for %s", tweet_id, exc_info=True)
        return jsonify({"ok": False, "error": "Could not load the video from X."}), 502

    response_headers = {}
    for header_name in [
        "Content-Type", "Content-Length", "Content-Range",
        "Accept-Ranges", "Cache-Control", "ETag", "Last-Modified",
    ]:
        header_value = upstream.headers.get(header_name)
        if header_value:
            response_headers[header_name] = header_value

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=1024 * 64):
                if chunk:
                    yield chunk
        except requests.RequestException:
            logger.warning("Video stream interrupted for %s", tweet_id)
        finally:
            upstream.close()

    return Response(
        stream_with_context(generate()),
        status=upstream.status_code,
        headers=response_headers,
        direct_passthrough=True,
    )


def _int_arg(name, default=None, maximum=None):
    raw = request.args.get(name)
    if raw in (None, ""):
        return default
    try:
        value = max(int(raw), 0)
    except ValueError:
        return default
    return min(value, maximum) if maximum else value


@app.get("/api/library")
def library_api():
    query = request.args.get("q", "")
    tag = request.args.get("tag", "")
    media_type = request.args.get("media_type", "")
    scope = request.args.get("scope", "all")
    limit = _int_arg("limit", maximum=MAX_LIMIT)  # optional; omitted = everything
    offset = _int_arg("offset", default=0)

    if scope not in {"all", "current"}:
        scope = "all"

    try:
        bookmarks = get_bookmarks(
            scope=scope, query=query, tag=tag, media_type=media_type, limit=limit, offset=offset
        )
        total = (
            count_bookmarks(scope=scope, query=query, tag=tag, media_type=media_type)
            if limit is not None
            else len(bookmarks)
        )
        payload = serialize_payload(bookmarks, source="cache", view="library", total=total)
    except Exception as exc:
        return error_response(exc)

    payload["filters"] = {"q": query, "tag": tag, "media_type": media_type, "scope": scope}
    if limit is not None:
        payload["paging"] = {"limit": limit, "offset": offset, "has_more": offset + len(bookmarks) < total}
    return jsonify(payload)


@app.get("/api/favorites")
def favorites_api():
    try:
        bookmarks = get_bookmarks(scope="all", favorite_only=True)
        return jsonify(serialize_payload(bookmarks, source="cache", view="favorites"))
    except Exception as exc:
        return error_response(exc)


@app.post("/api/bookmarks/<tweet_id>/tags")
def update_tags_api(tweet_id):
    payload = request.get_json(silent=True) or {}

    try:
        bookmark = update_bookmark_tags(tweet_id, payload.get("tags", []))
    except Exception as exc:
        return error_response(exc)

    if bookmark is None:
        return jsonify({"ok": False, "error": "Bookmark not found."}), 404
    return jsonify({"ok": True, "bookmark": bookmark})


@app.post("/api/bookmarks/<tweet_id>/favorite")
def favorite_bookmark_api(tweet_id):
    payload = request.get_json(silent=True) or {}

    try:
        bookmark = set_bookmark_favorite(tweet_id, bool(payload.get("is_favorite")))
    except Exception as exc:
        return error_response(exc)

    if bookmark is None:
        return jsonify({"ok": False, "error": "Bookmark not found."}), 404
    return jsonify({"ok": True, "bookmark": bookmark})


def _export_guard():
    if not has_cache():
        return jsonify({"ok": False, "error": "No bookmarks stored yet. Refresh first."}), 400
    return None


@app.get("/api/export.txt")
def export_txt_api():
    blocked = _export_guard()
    if blocked:
        return blocked
    text_payload = export_links_text(get_bookmarks(scope="current"))
    return Response(
        text_payload,
        mimetype="text/plain",
        headers={"Content-Disposition": 'attachment; filename="bookmarks.txt"'},
    )


@app.get("/api/export.csv")
def export_csv_api():
    blocked = _export_guard()
    if blocked:
        return blocked
    csv_payload = export_links_csv(get_bookmarks(scope="current"))
    return Response(
        csv_payload,
        mimetype="text/csv",
        headers={"Content-Disposition": 'attachment; filename="bookmarks.csv"'},
    )


if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG", "").lower() in {"1", "true", "yes"})
