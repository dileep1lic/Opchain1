"""
ASGI config for myproject project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/6.0/howto/deployment/asgi/
"""

import asyncio
import os
from django.core.asgi import get_asgi_application
from channels.routing import ProtocolTypeRouter, URLRouter
from channels.auth import AuthMiddlewareStack
import mystock.routing

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'myproject.settings')

# ✅ Thread pool size बढ़ाएं — sync views के लिए
# Default = CPU cores. Polling APIs के लिए ज़्यादा threads चाहिए
os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")  # development only


class _SuppressCancelledError:
    """
    ASGI-level wrapper जो client-disconnect errors को gracefully handle करता है।

    यह errors तब आती हैं जब browser:
      - Page reload/close करता है
      - WebSocket disconnect करता है
      - In-flight HTTP request cancel करता है

    यह एक expected behavior है — actual application error नहीं।
    इसे ASGI level पर catch करना सबसे clean solution है क्योंकि:
      - Daphne/asyncio event loop तक नहीं पहुँचता (जो stderr पर print करता है)
      - Python logging system को bypass करता है
      - किसी view या middleware को modify नहीं करना पड़ता

    Handled errors:
      1. asyncio.CancelledError — request task cancel हुआ
      2. RuntimeError("CurrentThreadExecutor already quit or is broken") —
         client disconnect के बाद Django का request_finished signal
         executor में submit होने की कोशिश करता है जो पहले ही बंद हो गया।
         यह भी harmless है।
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        try:
            await self.app(scope, receive, send)
        except asyncio.CancelledError:
            # Client ने connection बंद कर दिया — बिल्कुल normal है, ignore करें
            pass
        except RuntimeError as e:
            # "CurrentThreadExecutor already quit or is broken" —
            # यह तब होता है जब client disconnect के बाद Django request_finished
            # signal fire करता है लेकिन executor already बंद हो चुका होता है।
            # यह भी client-disconnect का side-effect है, actual error नहीं।
            if "CurrentThreadExecutor" in str(e):
                pass
            else:
                raise


_django_http_app = get_asgi_application()

application = ProtocolTypeRouter({
    # HTTP requests — CancelledError wrapper के साथ
    "http": _SuppressCancelledError(_django_http_app),
    # WebSocket — channels का अपना lifecycle management है
    "websocket": AuthMiddlewareStack(
        URLRouter(mystock.routing.websocket_urlpatterns)
    ),
})