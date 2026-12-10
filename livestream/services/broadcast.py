from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync

from livestream.services.session_state import set_session_state


def broadcast_session_update(session_id, data, session_obj=None):
    """Push a live-session change to everyone watching that session.

    Call it after changing a session's status. It first caches the new
    state in Redis (via set_session_state) so a client that joins
    later reads the same thing, then sends `data` to the channel group
    "session_<id>" over Django Channels. A Redis failure is swallowed on purpose:
    the broadcast still goes out.
    """
    channel_layer = get_channel_layer()

    # Update the cached state in Redis first, so late joiners see it.
    if session_obj:
        try:
            set_session_state(session_obj)
        except Exception:
            pass  # don't break system if Redis fails

    if not channel_layer:
        return

    async_to_sync(channel_layer.group_send)(
        f"session_{session_id}",
        {
            "type": "session_update",
            "data": data,
        },
    )
