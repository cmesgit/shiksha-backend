"""The private file transfer routes (RC-017).

``api-contracts.md`` §File transfer APIs, browser plane only:

    POST transfers/                 B  offer one file to one person
    GET  transfers/{id}/            B  sender or recipient reads
    POST transfers/{id}/decision/   B  recipient accepts or rejects
    POST transfers/{id}/start/      B  sender begins; gets the stream binding
    POST transfers/{id}/receipt/    B  recipient's verified (or failed) verdict
    POST transfers/{id}/cancel/     B  either party stops it

Every decision lives in ``transfers``; a view parses, authenticates the
plane, delegates and serialises. The durable routes (upload-parts,
upload-complete, download) are RC-019's and do not exist yet — a durable
offer is refused 422 by the service.

No route accepts file bytes, and none ever will on this plane: the bytes go
browser to browser over LiveKit, and the server stores metadata only.
"""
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
