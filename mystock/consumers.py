# consumers.py
import json
import logging
from channels.generic.websocket import AsyncWebsocketConsumer

logger = logging.getLogger(__name__)

class OptionChainConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.group_name = "live_options_group"
        self._is_connected = False
        # क्लाइंट को ग्रुप में जोड़ें
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()
        self._is_connected = True

    async def disconnect(self, close_code):
        self._is_connected = False
        # क्लाइंट को ग्रुप से हटाएँ
        try:
            await self.channel_layer.group_discard(self.group_name, self.channel_name)
        except Exception:
            pass

    # यह फंक्शन तब कॉल होगा जब run_sync_async सिग्नल भेजेगा
    async def send_data_update(self, event):
        # FIX: Page reload पर connection बंद हो जाती है लेकिन Channel Layer में
        # pending messages रह सकते हैं — उन्हें silently discard करो।
        if not getattr(self, '_is_connected', False):
            return
        try:
            await self.send(text_data=json.dumps({
                "symbol":      event.get("symbol"),
                "spot_price":  event.get("spot_price"),
                "data_time":   event.get("data_time"),
                "close_price": event.get("close_price"),
                "message":     event.get("message", "UPDATE_NOW"),
                "r_strike":    event.get("r_strike"),
                "s_strike":    event.get("s_strike"),
                "r_entry":     event.get("r_entry"),
                "s_entry":     event.get("s_entry"),
                "r_status":    event.get("r_status"),
                "s_status":    event.get("s_status"),
                "scenario_no": event.get("scenario_no"),
                "final_view":  event.get("final_view"),
            }))
        except Exception as e:
            # Closed connection पर send करने की कोशिश — silently ignore करो
            self._is_connected = False
            logger.debug(f"WebSocket send skipped (client disconnected): {e}")
