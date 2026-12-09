"""The private file transfer routes (RC-017).

``api-contracts.md`` §File transfer APIs, browser plane only:

    POST transfers/                 B  offer one file to one person
    GET  transfers/{id}/            B  sender or recipient reads
    POST transfers/{id}/decision/   B  recipient accepts or rejects
    POST transfers/{id}/start/      B  sender begins; gets the stream binding
    POST transfers/{id}/receipt/    B  recipient's verified (or failed) verdict
    POST transfers/{id}/cancel/     B  either party stops it

Durable routes (RC-019):

    POST transfers/{id}/upload-parts/     B  sender: short-lived URLs for parts
    POST transfers/{id}/upload-complete/  B  sender: stitch, then quarantine
    GET  transfers/{id}/download/         B  recipient: the scanned-clean file
    PUT  transfers/{id}/parts/{n}/?token  —  local backend only: where a part
                                             URL points. Authorised by its
                                             signed token alone, exactly as a
                                             presigned S3 URL is.

Every decision lives in ``transfers``; a view parses, authenticates the
plane, delegates and serialises.

A realtime transfer's bytes never touch this server — they go browser to
browser over LiveKit. Only the local durable backend's part route takes file
bytes, and only into quarantine.
"""
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from . import policy
from . import transfers as svc
from .auth import collaboration_endpoint, idempotency_guard, ok, parse_body


def _route(name):
    return f"transfers:{name}"


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@collaboration_endpoint()
def create_transfer(request):
    principal = policy.principal_from_request(request)
    replay, commit = idempotency_guard(request, _route("create"), principal)
    if replay is not None:
        return replay
    body = parse_body(request, required=("sender_binding_id", "recipient_binding_id",
                                         "name", "size_bytes", "sha256", "mode"),
                      optional=("mime",))
    t = svc.offer(principal=principal,
                  sender_binding_id=body["sender_binding_id"],
                  recipient_binding_id=body["recipient_binding_id"],
                  name=body["name"], size_bytes=body["size_bytes"],
                  mime=body.get("mime"), sha256=body["sha256"], mode=body["mode"])
    return commit(ok(svc.serialize(t), status=201))


@api_view(["GET"])
@permission_classes([IsAuthenticated])
@collaboration_endpoint(unsafe=False)
def read_transfer(request, transfer_id):
    principal = policy.principal_from_request(request)
    return ok(svc.serialize(svc.read(transfer_id, principal=principal)))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@collaboration_endpoint()
def decide_transfer(request, transfer_id):
    principal = policy.principal_from_request(request)
    replay, commit = idempotency_guard(request, _route("decision"), principal)
    if replay is not None:
        return replay
    body = parse_body(request, required=("accept", "expected_version"))
    t = svc.decide(transfer_id, principal=principal, accept=body["accept"],
                   expected_version=body["expected_version"])
    return commit(ok(svc.serialize(t)))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@collaboration_endpoint()
def start_transfer(request, transfer_id):
    principal = policy.principal_from_request(request)
    replay, commit = idempotency_guard(request, _route("start"), principal)
    if replay is not None:
        return replay
    body = parse_body(request, required=("expected_version",))
    t, stream = svc.start(transfer_id, principal=principal,
                          expected_version=body["expected_version"])
    return commit(ok({"transfer": svc.serialize(t), **stream}))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@collaboration_endpoint()
def transfer_receipt(request, transfer_id):
    principal = policy.principal_from_request(request)
    replay, commit = idempotency_guard(request, _route("receipt"), principal)
    if replay is not None:
        return replay
    body = parse_body(request, required=("expected_version", "bytes_received",
                                         "sha256", "result"),
                      optional=("reason",))
    t = svc.receipt(transfer_id, principal=principal,
                    expected_version=body["expected_version"],
                    bytes_received=body["bytes_received"], sha256=body["sha256"],
                    result=body["result"], reason=body.get("reason"))
    return commit(ok(svc.serialize(t)))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@collaboration_endpoint()
def cancel_transfer(request, transfer_id):
    principal = policy.principal_from_request(request)
    replay, commit = idempotency_guard(request, _route("cancel"), principal)
    if replay is not None:
        return replay
    body = parse_body(request, required=("reason",))
    t = svc.cancel(transfer_id, principal=principal, reason=body["reason"])
    return commit(ok(svc.serialize(t)))


# ── Durable (RC-019) ──────────────────────────────────────────────────────


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@collaboration_endpoint()
def transfer_upload_parts(request, transfer_id):
    principal = policy.principal_from_request(request)
    replay, commit = idempotency_guard(request, _route("upload-parts"), principal)
    if replay is not None:
        return replay
    body = parse_body(request, required=("part_numbers",))
    data = svc.upload_parts(transfer_id, principal=principal,
                            part_numbers=body["part_numbers"],
                            api_base=request.build_absolute_uri("/"))
    return commit(ok(data))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@collaboration_endpoint()
def transfer_upload_complete(request, transfer_id):
    principal = policy.principal_from_request(request)
    replay, commit = idempotency_guard(request, _route("upload-complete"), principal)
    if replay is not None:
        return replay
    body = parse_body(request, required=("parts", "expected_version"))
    t = svc.complete_upload(transfer_id, principal=principal, parts=body["parts"],
                            expected_version=body["expected_version"])
    return commit(ok({"transfer": svc.serialize(t), "state": t.state}))


@api_view(["GET"])
@permission_classes([IsAuthenticated])
@collaboration_endpoint(unsafe=False)
def transfer_download(request, transfer_id):
    principal = policy.principal_from_request(request)
    return svc.download(transfer_id, principal=principal)


def _envelope(code, detail, status):
    import uuid as _uuid
    response = JsonResponse({"code": code, "detail": detail,
                             "request_id": str(_uuid.uuid4())}, status=status)
    response["Cache-Control"] = "no-store"
    return response


@csrf_exempt
def transfer_put_part(request, transfer_id, number):
    """PUT one part (local backend). No cookie, no CSRF, no idempotency key:
    the signed ``token`` is the whole authority, scoped to this transfer, this
    upload attempt and this part number for five minutes — the same shape as
    the presigned S3 URL the other backend hands out, and a PUT of the same
    part twice simply replaces it."""
    from .policy import feature_enabled

    if request.method != "PUT":
        return _envelope("method_not_allowed", "Use PUT.", 405)
    if not feature_enabled():
        return _envelope("not_found", "Not found.", 404)
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0) or None
    except ValueError:
        length = None
    try:
        etag = svc.put_part(transfer_id, number, token=request.GET.get("token", ""),
                            read=request.read, content_length=length)
    except svc.TransferError as exc:
        return _envelope(exc.code, exc.detail, exc.status)
    response = JsonResponse({"number": number, "etag": etag})
    response["ETag"] = f'"{etag}"'
    response["Cache-Control"] = "no-store"
    return response
