import asyncio
from django.core.cache import cache
from django.contrib.auth import logout
from django.shortcuts import redirect
from django.contrib import messages
from django.http import HttpResponse

try:
    # Django 4.1+ / asgiref 3.5+ — wrapped async functions को सही detect करता है
    from asgiref.sync import iscoroutinefunction, markcoroutinefunction
except ImportError:
    from asyncio import iscoroutinefunction
    markcoroutinefunction = None


class SuppressCancelledErrorMiddleware:
    """
    जब यूजर ब्राउज़र में पेज रीलोड (F5) करता है या टैब बंद करता है,
    तो ब्राउज़र इन-फ्लाइट रिक्वेस्ट्स को कैंसिल (Abort) कर देता है।
    ASGI/asgiref में यह asyncio.CancelledError फेंकता है।
    यह मिडलवेयर उस कैंसिलेशन को ग्रेसफुली हैंडल करता है ताकि कंसोल में अनावश्यक
    CancelledError ट्रेसबैक न आए।
    """
    sync_capable = True
    async_capable = True

    def __init__(self, get_response):
        self.get_response = get_response
        if iscoroutinefunction(self.get_response):
            if markcoroutinefunction is not None:
                markcoroutinefunction(self)

    def __call__(self, request):
        if iscoroutinefunction(self.get_response):
            return self._async_call(request)
        try:
            return self.get_response(request)
        except asyncio.CancelledError:
            return HttpResponse(status=499, reason="Client Closed Request")

    async def _async_call(self, request):
        try:
            return await self.get_response(request)
        except asyncio.CancelledError:
            return HttpResponse(status=499, reason="Client Closed Request")


class KickOutMiddleware:
    """
    एक ही यूजर के multiple sessions को handle करने वाला middleware।
    Sync (HTTP) और Async (WebSocket/ASGI) दोनों को नेटिव support करता है।
    asgiref.sync.iscoroutinefunction use करता है ताकि wrapped async
    functions भी सही detect हों।
    """
    sync_capable = True
    async_capable = True

    def __init__(self, get_response):
        self.get_response = get_response
        # अगर downstream async है, तो इस middleware को भी async mark करें
        if iscoroutinefunction(self.get_response):
            if markcoroutinefunction is not None:
                markcoroutinefunction(self)

    def __call__(self, request):
        # asgiref-wrapped async functions को सही detect करता है
        if iscoroutinefunction(self.get_response):
            return self._async_call(request)

        # ---- Sync path (Normal HTTP requests) ----
        if request.user.is_authenticated:
            current_session_key = request.session.session_key

            # Cache से निकालें कि इस यूजर का सबसे लेटेस्ट लॉगिन सेशन कौन सा है
            latest_session_key = cache.get(f"user_login_{request.user.pk}")

            # अगर लेटेस्ट सेशन मौजूद है और वह मौजूदा (Current) ब्राउज़र के सेशन से अलग है...
            if latest_session_key and current_session_key != latest_session_key:
                logout(request)
                messages.error(
                    request,
                    "⚠️ आपका अकाउंट किसी दूसरे डिवाइस पर लॉगिन हो गया है, "
                    "इसलिए आपको यहाँ से लॉगआउट कर दिया गया है।",
                )
                return redirect("login")

        try:
            return self.get_response(request)
        except asyncio.CancelledError:
            return HttpResponse(status=499, reason="Client Closed Request")

    async def _async_call(self, request):
        """Async path — WebSocket और async views के लिए।"""
        from asgiref.sync import sync_to_async
        if hasattr(request, "auser"):
            user = await request.auser()
        else:
            user = await sync_to_async(lambda: getattr(request, 'user', None))()

        if user and getattr(user, 'is_authenticated', False):
            current_session_key = request.session.session_key
            latest_session_key = cache.get(f"user_login_{user.pk}")

            if latest_session_key and current_session_key != latest_session_key:
                await sync_to_async(logout)(request)
                messages.error(
                    request,
                    "⚠️ आपका अकाउंट किसी दूसरे डिवाइस पर लॉगिन हो गया है, "
                    "इसलिए आपको यहाँ से लॉगआउट कर दिया गया है।",
                )
                return redirect("login")

        try:
            return await self.get_response(request)
        except asyncio.CancelledError:
            return HttpResponse(status=499, reason="Client Closed Request")