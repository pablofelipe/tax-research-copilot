
from app.call_limits import GROQ_GENERATE, OLLAMA_EMBED, OLLAMA_GENERATE, CallLimits


def test_http_timeout_fails_a_dead_host_on_connect_not_on_the_read_budget():
    timeout = CallLimits(connect=5.0, read=600.0, deadline=900.0).http_timeout()

    assert (timeout.connect, timeout.read) == (5.0, 600.0)


def test_every_call_deadline_leaves_room_for_at_least_one_retry_after_a_full_read():
    # A deadline no longer than one read timeout would make retry useless
    # for the slowest failure mode (a read that times out).
    assert all(
        limits.deadline > limits.read for limits in (GROQ_GENERATE, OLLAMA_GENERATE, OLLAMA_EMBED)
    )
