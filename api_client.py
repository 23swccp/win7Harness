# -*- coding: utf-8 -*-
"""网络调用：流式输出、Esc 停止检查和连续失败熔断。"""

import sys, json, time, copy, queue, threading, requests
import os, base64, hashlib, tempfile
import config
from config import API, KEY, MODEL, THRESH, COOL, MAX_CHARS
from file_tools import TOOLS
from terminal import poll_control

# 网络状态由本模块维护，聊天模块通过 api.STOP 读取停止标志。
FAILS = 0
OPEN = False
UNTIL = 0.0
STOP = False
EXIT = False


def store_image(path):
    """将本地图片保存到工作区，历史中只记录引用。"""
    path = os.path.abspath(os.path.expanduser(path.strip().strip('"')))
    limit = getattr(config, "MAX_IMAGE_BYTES", 5 * 1024 * 1024)
    with open(path, "rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Image exceeds MAX_IMAGE_BYTES")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime, ext = "image/png", ".png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime, ext = "image/jpeg", ".jpg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        mime, ext = "image/gif", ".gif"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime, ext = "image/webp", ".webp"
    else:
        raise ValueError("Unsupported image format (use PNG, JPEG, GIF or WebP)")
    digest = hashlib.sha256(data).hexdigest()
    relative = os.path.join(".win7harness", "attachments", digest + ext)
    target = os.path.join(config.ROOT, relative)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".image-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)
    return {"path": relative, "name": os.path.basename(path), "mime": mime, "sha256": digest, "size": len(data)}


def prepare_messages(msgs):
    """只在请求副本中展开图片，避免在上下文文件中保存 Base64。"""
    messages = copy.deepcopy(msgs)
    total = 0
    for message in messages:
        images = message.pop("images", [])
        if not images:
            continue
        parts = [{"type": "text", "text": message.get("content") or ""}]
        for image in images:
            with open(os.path.join(config.ROOT, image["path"]), "rb") as f:
                data = f.read()
            if hashlib.sha256(data).hexdigest() != image["sha256"]:
                raise ValueError("Image attachment changed: " + image["name"])
            total += len(data)
            if total > getattr(config, "MAX_REQUEST_IMAGE_BYTES", 20 * 1024 * 1024):
                raise ValueError("Images exceed MAX_REQUEST_IMAGE_BYTES; compact the context")
            encoded = base64.b64encode(data).decode("ascii")
            parts.append({"type": "image_url", "image_url": {"url": "data:" + image["mime"] + ";base64," + encoded}})
        message["content"] = parts
    return messages


def check_control():
    global STOP, EXIT

    command = poll_control()
    if command:
        STOP = True
        EXIT = command == "/exit"
        print("\n[Exiting]" if EXIT else "\n[Stopped]", flush=True)

    return STOP


# 网络在后台读取；主线程每 0.05 秒检查命令，连接等待时也能返回输入提示。
def network_lines(msgs, with_tools=True, max_tokens=None):
    if OPEN and time.time() < UNTIL:
        raise RuntimeError("Circuit breaker open")
    packets = queue.Queue(maxsize=16)
    cancelled = threading.Event()
    payload = {"model": MODEL, "messages": prepare_messages(msgs), "stream": True}
    if with_tools:
        payload["tools"] = TOOLS
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    headers = {"Authorization": "Bearer " + KEY}

    def put(kind, value=None):
        while not cancelled.is_set():
            try:
                packets.put((kind, value), timeout=0.05)
                return
            except queue.Full:
                pass

    def read():
        r = None

        try:
            r = requests.post(API, headers=headers, json=payload, timeout=(5, 60), stream=True)
            try:
                r.raise_for_status()
            except requests.HTTPError as e:
                raise RuntimeError("API HTTP error: %s; %s" % (e, r.text[:MAX_CHARS])) from e
            if cancelled.is_set():
                return

            for line in r.iter_lines(chunk_size=1):
                if cancelled.is_set():
                    break
                put("line", line)
        except Exception as e:
            put("error", e)
        finally:
            if r is not None:
                try:
                    r.close()
                except Exception:
                    pass
            put("done")

    threading.Thread(target=read, daemon=True).start()
    try:
        while not check_control():
            try:
                kind, value = packets.get(timeout=0.05)
            except queue.Empty:
                continue
            if kind == "error":
                raise value
            if kind == "done":
                return
            yield value
    finally:
        # 取消后的响应不再显示或执行；后台读取结束后关闭连接。
        cancelled.set()


def stream(msgs):
    global FAILS, OPEN, UNTIL, STOP

    STOP = False
    if OPEN:
        if time.time() < UNTIL:
            raise RuntimeError("Circuit breaker open")
        OPEN = False
        FAILS = 0

    lines = network_lines(msgs)
    content = ""
    buf = {}

    try:
        for line in lines:
            if not line or not line.startswith(b"data:"):
                continue
            pl = line[5:].strip()
            if pl == b"[DONE]":
                break

            packet = json.loads(pl)
            if packet.get("error"):
                raise RuntimeError("API stream error: %s" % json.dumps(packet, ensure_ascii=False))
            choices = packet.get("choices") or []
            if not choices:
                continue
            d = choices[0].get("delta") or {}
            if d.get("content"):
                content += d["content"]
                sys.stdout.write(d["content"])
                sys.stdout.flush()

            # 同一个工具调用的参数可能分多段到达，按索引拼接。
            for tc in d.get("tool_calls") or []:
                i = tc.get("index", 0)
                s = buf.setdefault(i, {"id": "", "name": "", "args": ""})
                if tc.get("id"):
                    s["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    s["name"] = fn["name"]
                if fn.get("arguments"):
                    s["args"] += fn["arguments"]
        FAILS = 0
    except Exception:
        FAILS += 1
        if FAILS >= THRESH and not OPEN:
            OPEN = True
            UNTIL = time.time() + COOL
            print("\n[Circuit open] %d failures; wait %d seconds" % (FAILS, COOL))
        raise
    finally:
        lines.close()

    # 只将能解析为 JSON 的工具参数交给聊天循环。
    tcs = []
    for i in sorted(buf):
        s = buf[i]
        if not s["id"] or not s["name"]:
            continue
        try:
            json.loads(s["args"] or "{}")
        except:
            continue
        tcs.append(
            {
                "id": s["id"],
                "type": "function",
                "function": {"name": s["name"], "arguments": s["args"] or "{}"},
            }
        )
    m = {"role": "assistant", "content": content or None}
    if tcs:
        m["tool_calls"] = tcs
    msgs.append(m)
    return content, tcs
