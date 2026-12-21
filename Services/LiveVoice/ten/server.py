"""One authenticated WebSocket owns one isolated TEN graph until disconnect."""
import asyncio
import hmac
import json
import os
from pathlib import Path
import re
import socket
import struct
import tempfile

from aiohttp import web, WSMsgType


VOLC_ASR = "bytedance_llm_based_asr"


def graph(source, rtc, peer=False, provider="qwen"):
    if provider not in ("qwen", "volcengine"):
        raise ValueError("Unknown TEN ASR provider")
    original = next(item for item in source["ten"]["predefined_graphs"]
                    if item["name"] == "voice_assistant_intent")["graph"]
    names = {"agora_rtc", "streamid_adapter"}
    if not peer:
        names.update(("aligned_periodic_asr", "agora_sos_eos", "agora_semantic_interruption", "mmeos"))
    nodes = {node["name"]: node for node in original["nodes"] if node["name"] in names}
    nodes["momo_bridge"] = dict(type="extension", name="momo_bridge", addon="momo_bridge",
                                extension_group="default")
    nodes["agora_rtc"]["property"] = dict(
        app_id=rtc["appID"], token=rtc["token"], channel=rtc["channel"],
        stream_id=rtc["agentUID"], remote_stream_id=rtc["uid"],
        subscribe_remote_stream_ids=[rtc["uid"]], subscribe_audio=True, publish_audio=True,
        subscribe_audio_sample_rate=16000, subscribe_audio_num_of_channels=1,
        subscribe_audio_samples_per_frame=160, audio_scenario=7, publish_data=False,
        sdk_log_file_path="/dev/null",
    )
    routes = {}

    def route(sender, medium, message, *targets):
        node = routes.setdefault(sender, {"extension": sender})
        node.setdefault(medium, []).append(dict(name=message, dest=[dict(extension=x) for x in targets]))

    route("agora_rtc", "audio_frame", "pcm_frame", "streamid_adapter")
    route("momo_bridge", "audio_frame", "pcm_frame", "agora_rtc")
    for name in ("on_user_joined", "on_user_left"):
        route("agora_rtc", "cmd", name, "momo_bridge")
    if peer:
        route("streamid_adapter", "audio_frame", "pcm_frame", "momo_bridge")
    else:
        if provider == "volcengine":
            nodes.pop("aligned_periodic_asr", None)
            recognizer = VOLC_ASR
            nodes[recognizer] = dict(
                name=recognizer, type="extension", addon=recognizer, extension_group="default",
                property=dict(dump=False, params=dict(
                    auth_method="api_key", api_key="${env:MOMO_VOLC_API_KEY}",
                    resource_id="volc.seedasr.sauc.duration",
                    api_url="wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async",
                    audio=dict(format="pcm", codec="raw", rate=16000, bits=16, channel=1),
                    segment_duration_ms=200, enable_utterance_grouping=False,
                    request=dict(model_name="bigmodel", enable_nonstream=True, result_type="single",
                                 show_utterances=True, enable_itn=True, enable_punc=True, enable_ddc=False,
                                 end_window_size=500))))
            nodes["momo_bridge"]["property"] = dict(provider=provider)
            route("momo_bridge", "data", "asr_finalize", recognizer)
            for name in ("asr_result", "asr_finalize_end", "error"):
                route(recognizer, "data", name, "momo_bridge")
        else:
            recognizer = "aligned_periodic_asr"
            asr = nodes[recognizer]["property"]
            asr["dump"] = False
            nodes["momo_bridge"]["property"] = {key: asr[key] for key in ("asr_url", "aligner_url")}
            nodes["momo_bridge"]["property"]["provider"] = provider
            route(recognizer, "data", "aligned_periodic_asr_result", "momo_bridge")
        route("streamid_adapter", "audio_frame", "pcm_frame", "momo_bridge", recognizer, "agora_sos_eos")
        route("agora_sos_eos", "cmd", "mmeos_eval", "mmeos")
        route("agora_sos_eos", "cmd", "llm_sos", "agora_semantic_interruption")
        route("agora_sos_eos", "audio_frame", "pcm_frame", "mmeos")
        for name in ("sos", "eos"):
            route("agora_sos_eos", "data", name, "momo_bridge")
            if provider == "qwen":
                route("momo_bridge", "data", name, recognizer)
        sos = nodes["agora_sos_eos"]["property"]
        sos["start_of_speech"]["mode"] = "semantic"
        sos["end_of_speech"]["mode"] = "semantic"
        sos["mmeos"]["enable"] = True
        nodes["mmeos"]["property"]["enable"] = True
        sos["dump"] = False
    config = dict(name="momo_streaming_asr", auto_start=True,
                  graph=dict(nodes=list(nodes.values()), connections=list(routes.values())))
    return {"ten": {"predefined_graphs": [config]}}


async def serve(request):
    if not hmac.compare_digest(request.headers.get("Authorization", ""), "Bearer " + os.environ["MOMO_TEN_KEY"]):
        raise web.HTTPUnauthorized()
    if request.app["busy"].locked():
        raise web.HTTPConflict()
    async with request.app["busy"]:
        ws = web.WebSocketResponse(heartbeat=8, max_msg_size=8192, compress=False)
        await ws.prepare(request)
        rtc = await ws.receive_json(timeout=8)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", rtc["channel"]):
            raise ValueError("invalid room")
        peer = os.environ.get("MOMO_TEST_PEER") == "1"
        provider = os.environ.get("MOMO_TEN_ASR", "qwen")
        config = graph(json.loads(Path("property-agroa-fd.json").read_text()), rtc, peer, provider)
        child_env = dict(os.environ, MOMO_UID=str(rtc["uid"]))
        if not peer and provider == "volcengine":
            child_env["MOMO_VOLC_API_KEY"] = read_key()
        parent, child = socket.socketpair()
        with tempfile.NamedTemporaryFile("w", suffix=".json") as file, parent:
            json.dump(config, file)
            file.flush()
            with child:
                proc = await asyncio.create_subprocess_exec(
                    "bin/start", "--property", file.name, pass_fds=(child.fileno(),),
                    env=dict(child_env, MOMO_SOCKET=str(child.fileno())),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
            reader, writer = await asyncio.open_connection(sock=parent)

            async def upstream():
                while line := await reader.readline():
                    await ws.send_str(line.decode())

            async def downstream():
                async for msg in ws:
                    if msg.type == WSMsgType.TEXT:
                        packet = msg.data.encode()
                    elif msg.type == WSMsgType.BINARY:
                        packet = msg.data
                    else:
                        return
                    writer.write(struct.pack("!I", len(packet)) + packet)
                    await writer.drain()

            tasks = [asyncio.create_task(fn()) for fn in (upstream, downstream, proc.wait)]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                writer.close()
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), 3)
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()
                await asyncio.gather(*tasks, return_exceptions=True)
                await ws.close()
        return ws


def read_key():
    key = Path(os.environ["MOMO_VOLC_KEY_FILE"]).read_text().strip()
    if not key or any(c.isspace() for c in key):
        raise ValueError("Invalid ASR credential file")
    return key


if __name__ == "__main__":
    if os.environ.get("MOMO_TEN_ASR") == "volcengine":
        read_key()
    app = web.Application()
    app["busy"] = asyncio.Lock()
    app.router.add_get("/session", serve)
    web.run_app(app, port=8080, access_log=None)
