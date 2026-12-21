"""Synchronous Calls adapter for the single-user TEN pilot."""
import asyncio
import concurrent.futures
import logging
import threading

import aiohttp
from agora_agent.agentkit.token import generate_client_token
from sessions import HTTP

from .pipeline import FinalConsumerError, VoicePipeline
from .intent import IntentShadow
from .tasks import CallTasks
from .dive import Dive


class TenEngine:
    def __init__(self, calls, config):
        self.calls = calls
        self.config = config
        self.loop = asyncio.new_event_loop()
        self.sessions = {}
        threading.Thread(target=self.loop.run_forever, name="pipecat", daemon=True).start()

    def _submit(self, coroutine, timeout=5):
        future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise
        except (aiohttp.ClientError, TypeError) as error:
            raise OSError("TEN connection failed") from error

    def binding(self, call_id):
        return self.calls.engines["convai"].binding(call_id)

    def credentials(self, rtc):
        return self.calls.engines["convai"].credentials(rtc)

    def discover(self, room):
        return room if room in self.sessions else None

    def join(self, call_id, rtc, ready, event):
        if event is not None:
            raise ValueError("invitations require ConvAI")
        return self._submit(self._open(call_id, rtc), timeout=16)

    async def _open(self, call_id, rtc):
        room = rtc["channel"]
        if room in self.sessions:
            return room
        url = self.calls.env.get("MOMO_JEV_URL")
        dive_enabled = self.calls.env.get("MOMO_PIPECAT_DIVE") == "1"
        token = generate_client_token(rtc["appID"], self.calls.env["AGORA_APP_CERTIFICATE"],
                                      room, rtc["agentUID"], token_expire=86400)
        http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30, sock_connect=5, sock_read=12))
        try:
            ws = await http.ws_connect(self.calls.env["MOMO_TEN_URL"], heartbeat=8,
                                       headers={"Authorization": "Bearer " + self.calls.env["MOMO_TEN_KEY"]})
            await ws.send_json(dict(rtc, token=token))
            hello = await ws.receive(timeout=12)
            if hello.type != aiohttp.WSMsgType.TEXT or hello.json().get("event") != "ready":
                raise ValueError("TEN startup failed")

            async def context(question):
                query = dict(id=call_id, queries=[question], window_status=True)
                try:
                    return await asyncio.to_thread(self.calls.mac, "/context", query)
                except (OSError, ValueError):
                    return {"context_unavailable": True}

            tasks = None
            probe_mode = "off"
            if dive_enabled or url:
                intent = IntentShadow(http, url, self.calls.journal(call_id),
                                      jev_mode=self.calls.env.get("MOMO_DIVE_JEV_MODE", "legacy"),
                                      jev_context=self.calls.env.get("MOMO_DIVE_JEV_CONTEXT", "1") == "1")
                dive = Dive(self.calls, HTTP, call_id) if dive_enabled else None
                if dive and url and intent.jev_mode != "readiness":
                    probe_mode = self.calls.env.get("MOMO_DIVE_STEP_DONE", "off")
                if dive and url and probe_mode in ("shadow", "verify"):
                    from .step_done import step_done
                    dive.step_done = lambda goal, event: step_done(http, url, goal, event)
                    dive.verify_early = probe_mode == "verify"
                tasks = CallTasks(intent, Dive.resolve, dive.execute if dive else None, dive=dive)
            pipeline = VoicePipeline(http, ws, self.config, rtc["uid"], None if dive_enabled else context,
                                     tasks=tasks)
            self.calls.journal(call_id).event("pipecat_mode", mode="operations_only" if dive_enabled else "voice",
                                              jev_mode=tasks.intent.jev_mode if tasks else "off", step_done=probe_mode,
                                              revision=self.calls.env.get("MOMO_VOICE_REVISION", "unknown"))
            self.sessions[room] = pipeline
            pipeline.background = asyncio.create_task(self._run(pipeline, call_id, http))
            return room
        except BaseException:
            await http.close()
            raise

    async def _run(self, pipeline, call_id, http):
        try:
            await pipeline.run()
        except FinalConsumerError as error:
            logging.warning("Pipecat final consumer stopped: %s", error)
        except (ValueError, OSError, KeyError, aiohttp.ClientError, asyncio.TimeoutError) as error:
            logging.warning("TEN disconnected: %s", type(error).__name__)
        finally:
            await http.close()
            if not pipeline.stopping:
                # Leave runs on this loop. Never block it acquiring the gateway lock.
                await asyncio.to_thread(self.calls.stop, call_id)

    async def _history(self, room, heartbeat=False):
        pipeline = self.sessions.get(room)
        if pipeline is None:
            return None if heartbeat else []
        return pipeline.history()

    def history(self, agent):
        return self._submit(self._history(agent))

    def heartbeat(self, agent):
        return self._submit(self._history(agent, heartbeat=True))

    def leave(self, agent):
        self._submit(self._close(agent), timeout=8)

    async def _close(self, agent):
        pipeline = self.sessions.pop(agent, None)
        if pipeline:
            pipeline.stopping = True
            await pipeline.ws.close()
            if not pipeline.background.done():
                pipeline.background.cancel()
                await asyncio.gather(pipeline.background, return_exceptions=True)
