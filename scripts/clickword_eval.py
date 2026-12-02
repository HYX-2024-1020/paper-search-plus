"""量测 clickWord（点选文字）自动解算的真实准确率。

做法：用已登录的浏览器上下文反复向 ``/verify-api/get`` 取一张点选验证码，本地解算后
把坐标按页面同样的格式（AES-128-ECB + PKCS7，键为 ``secretKey``）提交到
``/verify-api/web/check``，以服务端判定为准统计通过率。

    python -X utf8 scripts/clickword_eval.py 12

结果写到 ``clickword_eval/results.json``（含每轮词表、坐标、服务端返回码）。
需要在已登录知网的机器上运行；每轮会向站点请求一张验证码，请勿高频调用。

``/verify-api/web/check`` 要求 ``ident`` 非空，任意 6 位十六进制即可（服务端仍按
captchaId 校验坐标），默认 ``d3624d``，可用 ``CW_IDENT`` 覆盖。
"""
import asyncio
import base64
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp" / "cnki"))

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from cnki import clickword as solver
from cnki.browser import close_context, get_context
from cnki.foreground import background_page

OUT = Path(os.environ.get("CLICKWORD_EVAL_DIR") or Path.cwd() / "clickword_eval")
JS_GET = """async (captchaType) => {
    const qs = new URLSearchParams(location.search);
    const body = {captchaType, clientUid: localStorage.getItem('clientUid') || '',
        ident: qs.get('ident') || '', captchaId: qs.get('captchaId') || '', ts: Date.now()};
    const r = await fetch('https://kns.cnki.net/verify-api/get', {method: 'POST', credentials: 'include',
        headers: {'Content-Type': 'application/json;charset=utf-8', uniplatform: 'NZKPT'},
        body: JSON.stringify(body)});
    const d = await r.json();
    return {code: d.code, message: d.message, words: d?.data?.wordList || null,
            img: d?.data?.originalImageBase64 || null, key: d?.data?.secretKey || null,
            token: d?.data?.token || null};
}"""
JS_CHECK = """async (payload) => {
    const r = await fetch('https://kns.cnki.net/verify-api/web/check', {method: 'POST', credentials: 'include',
        headers: {'Content-Type': 'application/json;charset=utf-8', uniplatform: 'NZKPT'},
        body: JSON.stringify(payload)});
    return await r.json();
}"""


def aes_encrypt(text: str, key: str) -> str:
    raw = key.encode("utf-8")[:16].ljust(16, b"\0")
    padder = padding.PKCS7(128).padder()
    data = padder.update(text.encode("utf-8")) + padder.finalize()
    encryptor = Cipher(algorithms.AES(raw), modes.ECB()).encryptor()
    return base64.b64encode(encryptor.update(data) + encryptor.finalize()).decode("ascii")


async def main(rounds=10):
    OUT.mkdir(parents=True, exist_ok=True)
    ctx = await get_context()
    page = await background_page(ctx)
    results = []
    try:
        await page.goto("https://kns.cnki.net/kns8s/", wait_until="domcontentloaded", timeout=25000)
        await asyncio.sleep(1.0)
        for i in range(rounds):
            got = await page.evaluate(JS_GET, "clickWord")
            if got.get("code") != "0" or not got.get("img"):
                print(i, "get failed", got.get("code"), str(got.get("message"))[:80])
                await asyncio.sleep(1.0)
                continue
            image = base64.b64decode(got["img"])
            path = OUT / f"attempt_{i:02d}.png"
            path.write_bytes(image)
            started = time.monotonic()
            from PIL import Image as _Image
            solved = solver.solve_image(_Image.open(path), got["words"])
            elapsed = time.monotonic() - started
            points = [{"x": int(round(solved["chosen"][w]["center"][0])),
                       "y": int(round(solved["chosen"][w]["center"][1]))}
                      for w in got["words"] if w in solved["chosen"]]
            if not solved.get("complete"):
                print(i, "incomplete solve", json.dumps(got["words"], ensure_ascii=True),
                      "elapsed", round(elapsed, 2))
                results.append({"i": i, "ok": False, "reason": "incomplete"})
                await asyncio.sleep(1.0)
                continue
            payload = {
                "captchaType": "clickWord",
                "pointJson": aes_encrypt(json.dumps(points, separators=(",", ":")), got["key"]),
                "token": got["token"],
                "ident": os.environ.get("CW_IDENT", "d3624d"),
                "returnUrl": "",
            }
            check = await page.evaluate(JS_CHECK, payload)
            ok = str(check.get("code")) == "0"
            results.append({"i": i, "ok": ok, "elapsed": round(elapsed, 2),
                            "words": got["words"], "points": points,
                            "code": check.get("code"), "message": check.get("message")})
            print(i, "OK" if ok else "FAIL", round(elapsed, 2), "s",
                  json.dumps(got["words"], ensure_ascii=True), points,
                  "" if ok else str(check.get("message"))[:60])
            await asyncio.sleep(1.0)
    finally:
        (OUT / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
        await page.close()
        await close_context()
    passed = sum(1 for r in results if r.get("ok"))
    print(f"\n{passed}/{len(results)} passed")


def cli():
    rounds = 10
    for arg in sys.argv[1:]:
        if arg.isdigit():
            rounds = int(arg)
    asyncio.run(main(rounds))


if __name__ == "__main__":
    cli()
