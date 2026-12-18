"""Which transport a route names, for a judge and for the dialog simulator alike."""

from __future__ import annotations

from collections.abc import Callable

from coder_eval.kernel.llm.litellm_transport import LiteLLMTransport
from coder_eval.kernel.llm.transport import JudgeTransport, MessagesApiTransport
from coder_eval.schema.inputs.routing import ApiRoute, BedrockRoute, DirectRoute, LiteLLMRoute
from coder_eval.schema.settings import Settings


def transport_for(route: ApiRoute | None, settings: Settings) -> JudgeTransport | None:
    """The transport a route names, or ``None`` when there is no route; the caller escalates ``None``.

    A direct route builds its transport from the settings of the host that makes the call.

    Raises:
        JudgeInfrastructureError: the route is direct and this host has no ``ANTHROPIC_API_KEY``.
    """
    if isinstance(route, DirectRoute):
        return MessagesApiTransport.direct(settings)
    if isinstance(route, BedrockRoute):
        return MessagesApiTransport.bedrock(route, settings)
    if isinstance(route, LiteLLMRoute):
        return LiteLLMTransport(route)
    return None


TransportFactory = Callable[[ApiRoute | None, Settings], JudgeTransport | None]
