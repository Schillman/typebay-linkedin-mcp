"""Thin LinkedIn REST client for the self-serve Share on LinkedIn product (UGC Post API).

Wire format per Microsoft Learn: linkedin/consumer/integrations/self-serve/share-on-linkedin.
"""

import logging
import time
import urllib.parse

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from .config import API_BASE, LINKEDIN_VERSION
from .safety import Image, Link, Video, strip_metadata

log = logging.getLogger(__name__)

_UPLOAD_KEY = "com.linkedin.digitalmedia.uploading.MediaUploadHttpRequest"
POLL_INTERVAL = 5
POLL_DEADLINE = 120


class LinkedInError(ToolError):
    """Raised with a message that is safe to show the user. Never contains tokens."""


class LinkedInUnknownOutcome(LinkedInError):
    """The request may have reached LinkedIn; the post may exist."""


def error_message(resp: httpx.Response) -> str:
    """The `message` field of a JSON error body, or "". Never falls back to raw text."""
    try:
        msg = resp.json().get("message")
    except (ValueError, AttributeError):  # non JSON body, or JSON that is not an object
        return ""
    return msg if isinstance(msg, str) else ""


def _explain(resp: httpx.Response) -> str:
    log.debug("LinkedIn error %s: %s", resp.status_code, resp.text[:500])  # raw body: log only
    status, msg = resp.status_code, error_message(resp)
    if status == 401:
        return "LinkedIn rejected the token (expired or revoked). Run: typebay-linkedin-mcp login"
    if status == 422 and "duplicate" in msg.lower():
        return "LinkedIn rejected the post as a duplicate of one published in the last 10 minutes."
    if status == 429:
        if "throttl" in msg.lower():
            return "LinkedIn is throttling comments (1 per minute). Wait a minute and retry."
        return "LinkedIn rate limit hit (150 requests per member per day). Try again later."
    if status == 403:
        return (
            "LinkedIn denied the request (403). The token's scopes do not cover this action "
            "(examples: resharing a connections-only post, posting as an organization), "
            "or the app lacks the Share on LinkedIn product."
        )
    if status == 410:
        return (
            "LinkedIn retired this endpoint (the UGC Post API is labelled Legacy). "
            "Check for a newer version of typebay-linkedin-mcp."
        )
    return f"LinkedIn API error {status}: {msg}" if msg else f"LinkedIn API error {status}."


class LinkedInClient:
    def __init__(self, access_token: str, author_urn: str, http: httpx.Client | None = None):
        self.author = author_urn
        self._http = http or httpx.Client(base_url=API_BASE, timeout=30)
        self._auth = {"Authorization": f"Bearer {access_token}"}
        self._headers = {**self._auth, "X-Restli-Protocol-Version": "2.0.0"}
        self._rest_headers = {**self._headers, "Linkedin-Version": LINKEDIN_VERSION}

    def _request(self, method: str, url: str, unknown_outcome: bool = False, **kw) -> httpx.Response:
        try:
            kw.setdefault("headers", self._headers)
            resp = self._http.request(method, url, **kw)
        except httpx.TransportError as e:
            log.debug("Transport error on %s %s: %r", method, url, e)
            if unknown_outcome:
                raise LinkedInUnknownOutcome(
                    "LinkedIn did not answer while publishing. The post may still have been published: "
                    "check your feed before previewing again."
                ) from None
            raise LinkedInError("LinkedIn did not answer (network error or timeout). Try again.") from None
        if resp.status_code >= 400:
            raise LinkedInError(_explain(resp))
        return resp

    def _register_upload(self, recipe: str) -> dict:
        return self._request(
            "POST",
            "/v2/assets?action=registerUpload",
            json={
                "registerUploadRequest": {
                    "recipes": [recipe],
                    "owner": self.author,
                    "serviceRelationships": [
                        {"relationshipType": "OWNER", "identifier": "urn:li:userGeneratedContent"}
                    ],
                }
            },
        ).json()["value"]

    def upload_image(self, image: Image) -> str:
        """Register, then upload. Returns the digitalmediaAsset URN."""
        value = self._register_upload("urn:li:digitalmediaRecipe:feedshare-image")
        upload_url = value["uploadMechanism"][_UPLOAD_KEY]["uploadUrl"]
        try:
            put = self._http.put(
                upload_url, content=strip_metadata(image.path.read_bytes(), image.mime), headers=self._auth
            )
        except httpx.TransportError:
            raise LinkedInError("Image upload failed (network error or timeout). Try again.") from None
        if put.status_code >= 400:
            raise LinkedInError(f"Image upload failed ({put.status_code}).")
        return value["asset"]

    def upload_video(self, video: Video) -> str:
        """Register, stream the file, then poll until the asset is AVAILABLE. Returns the asset URN."""
        value = self._register_upload("urn:li:digitalmediaRecipe:feedshare-video")
        upload_url = value["uploadMechanism"][_UPLOAD_KEY]["uploadUrl"]
        try:
            with video.path.open("rb") as f:
                put = self._http.put(upload_url, content=f, headers=self._auth)
        except httpx.TransportError:
            raise LinkedInError("Video upload failed (network error or timeout). Try again.") from None
        if put.status_code >= 400:
            raise LinkedInError(f"Video upload failed ({put.status_code}).")
        asset = value["asset"]
        waited = 0
        while True:  # polling the GET is idempotent, unlike the post
            recipes = self._request("GET", f"/v2/assets/{asset.rsplit(':', 1)[-1]}").json().get("recipes", [])
            statuses = [r.get("status") for r in recipes]
            if {"CLIENT_ERROR", "SERVER_ERROR"} & set(statuses):
                raise LinkedInError("LinkedIn could not process the video. Check it is a valid MP4.")
            if statuses and all(s == "AVAILABLE" for s in statuses):
                return asset
            if waited >= POLL_DEADLINE:
                raise LinkedInError(
                    f"LinkedIn is still processing the video after {POLL_DEADLINE} seconds. Try again later."
                )
            time.sleep(POLL_INTERVAL)
            waited += POLL_INTERVAL

    def create_post(
        self,
        text: str,
        visibility: str,
        images: list[Image],
        link: Link | None = None,
        video: Video | None = None,
        reshare_of: str | None = None,
        attributes: list[dict] | None = None,
    ) -> str:
        content: dict = {
            "shareCommentary": {"text": text, **({"attributes": attributes} if attributes else {})},
            "shareMediaCategory": "IMAGE" if images else "NONE",
        }
        if images:
            content["media"] = [
                {
                    "status": "READY",
                    "description": {"text": im.alt},
                    "media": self.upload_image(im),
                    "title": {"text": im.alt or im.path.stem},
                }
                for im in images
            ]
        if video:
            content["shareMediaCategory"] = "VIDEO"
            content["media"] = [
                {"status": "READY", "media": self.upload_video(video), "title": {"text": video.path.stem}}
            ]
        if link:
            content["shareMediaCategory"] = "ARTICLE"
            media = {"status": "READY", "originalUrl": link.url}
            if link.title:
                media["title"] = {"text": link.title}
            if link.description:
                media["description"] = {"text": link.description}
            content["media"] = [media]
        body = {
            "author": self.author,
            "lifecycleState": "PUBLISHED",
            "specificContent": {"com.linkedin.ugc.ShareContent": content},
            "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": visibility},
        }
        if reshare_of:
            body["responseContext"] = {"parent": reshare_of}
        return self._request("POST", "/v2/ugcPosts", unknown_outcome=True, json=body).headers["x-restli-id"]

    def add_comment(self, post_urn: str, text: str, reply_to: str | None = None) -> None:
        """Top-level comment on the post, or with reply_to (a comment URN) a nested reply to that comment."""
        body: dict = {"actor": self.author, "message": {"text": text}}
        if reply_to:
            body |= {"object": post_urn, "parentComment": reply_to}
        quoted = urllib.parse.quote(reply_to or post_urn, safe="")
        self._request("POST", f"/v2/socialActions/{quoted}/comments", json=body)

    def like(self, post_urn: str) -> None:
        quoted = urllib.parse.quote(post_urn, safe="")
        self._request(
            "POST", f"/v2/socialActions/{quoted}/likes", json={"actor": self.author, "object": post_urn}
        )

    def unlike(self, post_urn: str) -> None:
        quoted, actor = (urllib.parse.quote(u, safe="") for u in (post_urn, self.author))
        self._request("DELETE", f"/v2/socialActions/{quoted}/likes/{actor}?actor={actor}")

    def edit_post(self, post_urn: str, text: str) -> None:
        self._request(
            "POST",
            f"/rest/posts/{urllib.parse.quote(post_urn, safe='')}",
            headers={**self._rest_headers, "X-RestLi-Method": "PARTIAL_UPDATE"},
            json={"patch": {"$set": {"commentary": text}}},
        )

    def delete_post(self, post_urn: str) -> None:
        self._request("DELETE", f"/v2/ugcPosts/{urllib.parse.quote(post_urn, safe='')}")


def post_url(urn: str) -> str:
    return f"https://www.linkedin.com/feed/update/{urn}/"
