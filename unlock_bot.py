import os, re, time, shutil, asyncio, logging, subprocess

from telethon import TelegramClient, events
from telethon.sessions import StringSession

# ================= CONFIG (GitHub Secrets se aata hai) =================
API_ID    = int(os.environ.get("API_ID", "0"))
API_HASH  = os.environ.get("API_HASH", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
OWNER_ID  = int(os.environ.get("OWNER_ID", "0"))

WORK       = "/tmp/unlock_work"
VOL        = "1900m"            # output part size (Telegram limit 2000 MiB se kam)
IDLE_LIMIT = 60 * 60            # 60 min kuch na aaye to job band

logging.basicConfig(format="%(asctime)s [%(levelname)s] %(message)s", level=logging.INFO)
log = logging.getLogger("bot")

state = {"files": [], "pwd": None, "pending": 0, "busy": False, "last": time.time()}


def sh(cmd, cwd=None):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def reset_dirs():
    shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(os.path.join(WORK, "in"), exist_ok=True)


def gb(n):
    return n / 1024**3


async def say(m, text):
    try:
        await m.edit(text)
    except Exception:
        pass


def prepare_parts(entries):
    """entries: [(path, original_name)] -> archive folder me sahi naam se rakho."""
    arch = os.path.join(WORK, "arch")
    os.makedirs(arch, exist_ok=True)
    names = [n.lower() for _, n in entries]
    out = []
    if len(set(names)) == len(names):
        for path, name in entries:
            dst = os.path.join(arch, name)
            os.replace(path, dst)
            out.append(dst)
    else:
        # naam same hain (jaise dono .001) -> size ke hisaab se .001, .002 ... rakho
        ordered = sorted(entries, key=lambda e: os.path.getsize(e[0]), reverse=True)
        base = re.sub(r"\.\d{3}$", "", ordered[0][1])
        for i, (path, _) in enumerate(ordered, 1):
            dst = os.path.join(arch, f"{base}.{i:03d}")
            os.replace(path, dst)
            out.append(dst)
    return arch, out


def pick_first(paths):
    for p in sorted(paths):
        if p.lower().endswith(".001"):
            return p
    for p in sorted(paths):
        if p.lower().endswith((".7z", ".zip")):
            return p
    return None


async def main():
    missing = [k for k, v in {"API_ID": API_ID, "API_HASH": API_HASH,
                              "BOT_TOKEN": BOT_TOKEN, "OWNER_ID": OWNER_ID}.items() if not v]
    if missing:
        raise SystemExit(f"Missing secrets: {', '.join(missing)}")

    reset_dirs()
    client = TelegramClient(StringSession(), API_ID, API_HASH, flood_sleep_threshold=3600)
    await client.start(bot_token=BOT_TOKEN)
    me = await client.get_me()
    log.info(f"Bot started: @{me.username}")
    stop = asyncio.Event()
    dl_lock = asyncio.Lock()          # files ek-ek karke download hongi (flood wait kam)

    async def fetch(msg, path, m, name):
        size = msg.file.size or 0
        done, last = 0, 0.0
        async with dl_lock:
            await say(m, f"📥 {name} downloading...")
            with open(path, "wb") as f:
                async for chunk in client.iter_download(msg.media, request_size=1024 * 1024):
                    f.write(chunk)
                    done += len(chunk)
                    state["last"] = time.time()
                    if time.time() - last > 20:
                        last = time.time()
                        pct = f"{done * 100 / size:.0f}% · " if size else ""
                        await say(m, f"📥 {name}\n{pct}{done/1024**2:.0f}/{size/1024**2:.0f} MB")

    def mine(e):
        return e.is_private and e.sender_id == OWNER_ID

    @client.on(events.NewMessage(incoming=True, func=mine, pattern=r"^/start"))
    async def h_start(e):
        state["last"] = time.time()
        await e.reply(
            "🔓 7z/ZIP Unlocker\n\n"
            "1) /pass <password>\n"
            "2) Saare archive parts bhejo\n"
            "3) /extract\n\n"
            "Output: password-free 7z parts (~1.9GB each)"
        )

    @client.on(events.NewMessage(incoming=True, func=mine, pattern=r"^/pass(?:@\S+)?\s+(.+)"))
    async def h_pass(e):
        state["last"] = time.time()
        state["pwd"] = e.pattern_match.group(1).strip()
        try:
            await e.delete()          # chat se password hata do
        except Exception:
            pass
        await client.send_message(e.chat_id, "🔑 Password set (message delete kar diya).")

    @client.on(events.NewMessage(incoming=True, func=mine, pattern=r"^/status"))
    async def h_status(e):
        total = sum(os.path.getsize(p) for p, _ in state["files"] if os.path.exists(p))
        await e.reply(
            f"Parts: {len(state['files'])} (downloading: {state['pending']})\n"
            f"Size: {gb(total):.2f} GB\n"
            f"Password: {'✅' if state['pwd'] else '❌'}"
        )

    @client.on(events.NewMessage(incoming=True, func=mine, pattern=r"^/cancel"))
    async def h_cancel(e):
        state.update(files=[], pwd=None)
        reset_dirs()
        await e.reply("Session cleared. Job band ho raha hai.")
        stop.set()

    @client.on(events.NewMessage(incoming=True,
              func=lambda e: mine(e) and e.message.document is not None))
    async def h_file(e):
        state["last"] = time.time()
        name = e.message.file.name or f"file_{e.id}"
        path = os.path.join(WORK, "in", f"{e.id:010d}__{name}")
        m = await e.reply(f"⏳ {name} queued...")
        state["pending"] += 1
        try:
            await fetch(e.message, path, m, name)
        except Exception as ex:
            state["pending"] -= 1
            await say(m, f"❌ Download failed: {ex}")
            return
        state["pending"] -= 1
        size = os.path.getsize(path)
        if any(n.lower() == name.lower() and os.path.exists(p) and os.path.getsize(p) == size
               for p, n in state["files"]):
            os.remove(path)
            await say(m, f"⚠️ {name} dobara aaya (same naam aur size), skip kar diya.")
            return
        state["files"].append((path, name))
        state["last"] = time.time()
        await say(m, f"✅ {name} ({os.path.getsize(path)/1024**2:.0f} MB)\n"
                     f"Total parts: {len(state['files'])}\n\nSend more, or /extract")

    @client.on(events.NewMessage(incoming=True, func=mine, pattern=r"^/extract"))
    async def h_extract(e):
        if state["busy"]:
            await e.reply("Already running."); return
        if state["pending"]:
            await e.reply("Abhi download chal raha hai, thoda ruko."); return
        if not state["files"]:
            await e.reply("Pehle files bhejo."); return
        if not state["pwd"]:
            await e.reply("Pehle password set karo: /pass <password>"); return

        state["busy"] = True
        pwd = state["pwd"]
        m = await e.reply("🔍 Detecting archive...")
        try:
            arch, paths = prepare_parts(state["files"])
            state["files"] = [(p, os.path.basename(p)) for p in paths]
            first = pick_first(paths)
            if not first:
                await say(m, "❌ Valid archive nahi mila (.7z/.zip/.001)."); return

            ex = os.path.join(WORK, "extracted")
            os.makedirs(ex, exist_ok=True)
            free = shutil.disk_usage(WORK).free
            await say(m, f"🔓 Extracting {os.path.basename(first)}...\n"
                         f"💾 Free disk: {gb(free):.1f} GB")

            rc, out = await asyncio.to_thread(
                sh, ["7z", "x", first, f"-p{pwd}", "-y", f"-o{ex}"])
            if rc != 0:
                if "wrong password" in out.lower():
                    await say(m, "❌ Password galat hai (ya archive corrupt hai)."); return
                tail = out.replace(pwd, "***")[-600:]
                await say(m, f"❌ Extract failed (code {rc}):\n{tail}"); return

            cnt, raw = 0, 0
            for root, _, fs in os.walk(ex):
                for f in fs:
                    cnt += 1
                    try: raw += os.path.getsize(os.path.join(root, f))
                    except OSError: pass

            for p in paths:                      # disk bachane ke liye original hata do
                try: os.remove(p)
                except OSError: pass

            await say(m, f"✅ Extracted {cnt:,} files ({gb(raw):.2f} GB)\n"
                         f"📦 Creating password-free 7z...")

            out_base = os.path.join(WORK, "unlocked.7z")
            rc, out = await asyncio.to_thread(
                sh, ["7z", "a", "-t7z", "-mx=1", "-mmt=on", f"-v{VOL}", out_base, "*"], ex)
            if rc != 0:
                await say(m, f"❌ Repack failed (code {rc}):\n{out[-600:]}"); return

            parts = sorted(
                os.path.join(WORK, f) for f in os.listdir(WORK)
                if f.startswith("unlocked.7z"))
            total = sum(os.path.getsize(p) for p in parts)
            shutil.rmtree(ex, ignore_errors=True)
            await say(m, f"✅ Ready: {len(parts)} part(s) · {gb(total):.2f} GB\n📤 Uploading...")

            for i, p in enumerate(parts, 1):
                mb = os.path.getsize(p) / 1024**2
                await client.send_file(
                    e.chat_id, p, force_document=True, part_size_kb=512,
                    caption=f"🔓 Part {i}/{len(parts)} · {mb:.0f} MB")
                os.remove(p)
                await client.send_message(e.chat_id, f"✅ Part {i} sent")

            await client.send_message(e.chat_id, "🎉 Done. Job band ho raha hai.")
            stop.set()
        except Exception as ex_:
            log.exception("extract flow failed")
            await say(m, f"❌ Error: {ex_}")
        finally:
            state["busy"] = False

    async def idle_watch():
        while not stop.is_set():
            await asyncio.sleep(60)
            if not state["busy"] and not state["pending"] \
                    and time.time() - state["last"] > IDLE_LIMIT:
                log.info("Idle timeout, exiting")
                try:
                    await client.send_message(OWNER_ID, "⏱ Idle timeout, job band ho gaya.")
                except Exception:
                    pass
                stop.set()

    try:
        await client.send_message(OWNER_ID, "✅ Bot ready. /pass <password> bhejo, phir files, phir /extract")
    except Exception as ex:
        log.warning(f"Owner ko message nahi gaya (pehle bot ko /start bhejo): {ex}")

    watcher = asyncio.create_task(idle_watch())
    await stop.wait()
    watcher.cancel()
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
