"""浏览器自动化：用 Playwright 操作网页。

为什么这比 GUI 点屏幕强：
- 网页有 DOM，能按文字/选择器精确定位，不依赖坐标
- 可以在后台跑，不抢你的鼠标键盘
- 不要求窗口可见

能干什么：
- 打开任意网页、读内容
- B站/抖音/淘宝/知乎等，只要能网页访问
- 点击、填表、截图
- 需要登录的站点，用持久化 profile 保存登录态

安全边界：
1. **只允许白名单域名**，不能随便访问（防钓鱼/内网）
2. 不填密码框（登录必须用户自己来）
3. 每个动作都要显式指定，不自动点链接
4. 有超时
"""
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from ..config import DATA_DIR

# 允许访问的域名（后缀匹配）
ALLOWED_DOMAINS = (
    "bilibili.com", "b23.tv",
    "douyin.com", "iesdouyin.com",
    "taobao.com", "tmall.com", "jd.com",
    "zhihu.com", "weibo.com",
    "github.com", "githubusercontent.com",
    "baidu.com", "bing.com",
    "csdn.net", "juejin.cn",
    "wikipedia.org", "stackoverflow.com",
    "qq.com", "163.com", "sina.com.cn",
    "youtube.com", "google.com", "duckduckgo.com",
    "python.org", "pypi.org",
)

# 绝不允许填的字段（密码类）
_SECRET_FIELDS = ("password", "passwd", "pwd", "密码", "验证码", "captcha")


class BrowserError(Exception):
    pass


def _playwright_ok():
    try:
        import playwright  # noqa: F401

        return True
    except ImportError:
        return False


def _http_ok():
    """HTTP 直取能不能用。

    bs4 不是必需的：requests 在就行，正文提取退化成正则剥标签。
    线上跑的是 .venv 里的 python，那里**装了 playwright 但没装 bs4**，
    只认 bs4 会让这条回退路直接不可用。
    """
    try:
        import requests  # noqa: F401

        return True
    except ImportError:
        return False


class Browser:
    """无头浏览器。"""

    def __init__(self, cfg):
        self.cfg = cfg.get("browser") or {}
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "browser"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.profile = self.root / "profile"
        self.enabled = bool(self.cfg.get("enabled", True))
        self.headless = bool(self.cfg.get("headless", True))
        self.timeout = int(self.cfg.get("timeout_s", 60))
        self.lock = threading.RLock()
        self._pw = None
        self._browser = None
        self._context = None

    def available(self):
        return bool(self.enabled and (_playwright_ok() or _http_ok()))

    def status(self):
        if not self.enabled:
            return "浏览器自动化已关闭"
        if _playwright_ok():
            state = "已启动" if self._context else "未启动"
            mode = "无头" if self.headless else "有界面"
            return f"浏览器 {mode}（{state}）"
        if _http_ok():
            # 本机没装 playwright（实测就是），退回 requests 直取 HTML。
            # 读正文、搜一下完全够用；点按钮/截图这类才真的需要浏览器。
            return "playwright 未装，用 HTTP 直取网页"
        return "缺少 playwright，也没装 requests"

    # ---------- HTTP 直取（不依赖浏览器） ----------

    def _http_get(self, url, max_bytes=2_000_000):
        """requests + bs4 取网页正文。playwright 不在时的替代路径。"""
        import requests

        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/124.0 Safari/537.36"),
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        requests_kw = {"headers": headers, "timeout": self.timeout,
                       "allow_redirects": True}
        try:
            r = requests.get(url, **requests_kw)
            r.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            # 系统代理通常是给浏览器用的，代理进程没开的时候
            # requests 会直接 ProxyError —— 国内站点直连反而没问题。
            # 实测这台机器系统代理指向 127.0.0.1:7897，那个端口没开，
            # 连 python.org 都读不了。失败一次就绕开代理再试。
            #
            # **必须用空字符串**，不是 None：requests 里 None 的含义是
            # "这个协议用默认代理"，等于啥都没改（踩过一次，重试照样失败）。
            if "proxy" not in str(exc).lower():
                raise
            r = requests.get(url, proxies={"http": "", "https": ""},
                             **requests_kw)
            r.raise_for_status()
        raw = r.content[:max_bytes]
        enc = r.encoding if (r.encoding and r.encoding.lower() != "iso-8859-1") \
            else r.apparent_encoding or "utf-8"
        html = raw.decode(enc, errors="replace")

        try:
            from bs4 import BeautifulSoup
        except ImportError:
            BeautifulSoup = None

        if BeautifulSoup is not None:
            soup = BeautifulSoup(html, "lxml")
            for tag in soup(["script", "style", "noscript", "svg", "iframe",
                             "link", "meta", "head"]):
                tag.decompose()
            root = soup.find("main") or soup.find("article") or soup.body or soup
            text = root.get_text("\n", strip=True)
        else:
            # 没有 bs4（线上 venv 就是）：正则剥标签。
            # 精度差一点，但读正文够用，而且不用多装一个包。
            h = re.sub(r"(?is)<(script|style|noscript|svg|head)[^>]*>.*?</\1>",
                       " ", html)
            h = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h[1-6]>", "\n", h)
            h = re.sub(r"(?s)<[^>]+>", " ", h)
            import html as _html

            text = _html.unescape(h)
            text = re.sub(r"[ \t\xa0]+", " ", text)
            text = re.sub(r"\n\s*\n+", "\n", text)

        # 有些站点（百度结果页）会把 CSS/JS 当正文塞进 body，
        # 拿到的是一坨 `html{font-size:100px}`。按行丢掉不像人话的。
        keep = []
        for line in text.split("\n"):
            t = line.strip()
            if not t or len(t) < 2:
                continue
            if t.startswith(("{", "}", "@media", "@-webkit", "var(", "/*")) \
                    or t.count("{") + t.count("}") >= 1 \
                    or t.lower().startswith(("html", "body", ".", "#")) and ":" in t:
                continue
            keep.append(t)
        text = "\n".join(keep)
        return re.sub(r"\n{3,}", "\n\n", text).strip()

    def _http_read(self, url, max_chars=2000):
        if not self._allowed(url):
            return None, "这个网站不在允许列表里"
        try:
            text = self._http_get(url)
        except Exception as exc:  # noqa: BLE001
            return None, f"读取出错：{str(exc)[:120]}"
        if not text:
            return None, "这一页没抓到正文（可能要登录或用 JavaScript 渲染）"
        return text[:max_chars], f"{len(text)} 字符"

    # ---------- 域名检查 ----------

    def _allowed(self, url):
        try:
            host = (urlparse(url).hostname or "").lower()
        except ValueError:
            return False
        if not host:
            return False
        for d in ALLOWED_DOMAINS:
            if host == d or host.endswith("." + d):
                return True
        return False

    # ---------- 启动 ----------

    def _ensure(self):
        """启动浏览器。

        用 launch_persistent_context 把登录态（cookie/localStorage）
        存到 profile 目录，下次启动自动带上——淘宝、知乎这类
        登录一次就不用再登。
        """
        if self._context:
            return self._context
        from playwright.sync_api import sync_playwright

        if not self._pw:
            self._pw = sync_playwright().start()

        self.profile.mkdir(parents=True, exist_ok=True)
        # 持久化上下文：不能同时开两个，用文件锁避开
        self._context = self._pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile),
            headless=self.headless,
            viewport={"width": 1280, "height": 900},
            locale="zh-CN",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ],
        )
        self._context.set_default_timeout(self.timeout * 1000)
        return self._context

    def login(self, url, wait_seconds=180):
        """打开有界面的浏览器，让用户自己登录。

        登录完 cookie 存进 profile，之后 headless 也带着。
        """
        if not self.available():
            return False, self.status()
        if not self._allowed(url):
            return False, "这个网站不在允许范围"

        old_headless = self.headless
        self.headless = False
        self.close()
        try:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            self._context = self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self.profile),
                headless=False,
                viewport={"width": 1280, "height": 900},
                locale="zh-CN",
                args=["--disable-blink-features=AutomationControlled",
                      "--no-first-run"],
            )
            page = (self._context.pages[0] if self._context.pages
                    else self._context.new_page())
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            # 等用户手动登录；期间每 3 秒看一眼有没有关窗口
            waited = 0
            while waited < wait_seconds:
                try:
                    if not self._context.pages:
                        break
                except Exception:  # noqa: BLE001
                    break
                time.sleep(3)
                waited += 3
            return True, f"登录窗口已关闭，cookie 已保存（等了 {waited}s）"
        except Exception as exc:  # noqa: BLE001
            return False, f"登录失败：{str(exc)[:150]}"
        finally:
            try:
                self.close()
            except Exception:  # noqa: BLE001
                pass
            self.headless = old_headless

    def close(self):
        with self.lock:
            try:
                if self._context:
                    self._context.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                if self._browser:
                    self._browser.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                if self._pw:
                    self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self._context = self._browser = self._pw = None

    # ---------- 操作 ----------

    def open(self, url, wait_ms=2000):
        """打开网页。返回 (page, 标题)。

        页面对象只在调用后存活，外部不要长期持有。

        playwright 不在时返回 (None, 原因) —— 不要在这里偷偷返回一个
        "假 page"，调用方（click/fill/shot）拿到 None 会正确地报错，
        而 read/search 已经自己改走 HTTP 了。
        """
        if not self.available():
            return None, self.status()
        if not _playwright_ok():
            return None, "没装 playwright，只能读正文，不能操作页面"
        if not str(url).startswith(("http://", "https://")):
            return None, "只支持 http/https"
        if not self._allowed(url):
            return None, f"这个网站不在允许范围：{urlparse(url).hostname}"

        with self.lock:
            ctx = self._ensure()
            page = ctx.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
                time.sleep(wait_ms / 1000.0)
                return page, page.title()
            except Exception as exc:  # noqa: BLE001
                try:
                    page.close()
                except Exception:  # noqa: BLE001
                    pass
                return None, f"打开失败：{str(exc)[:150]}"

    def read(self, url, selector=None, max_chars=2000):
        """打开网页读正文。playwright 不在时用 HTTP 直取。"""
        if not _playwright_ok():
            return self._http_read(url, max_chars)
        page, note = self.open(url)
        if not page:
            return None, note
        try:
            if selector:
                el = page.query_selector(selector)
                text = el.inner_text() if el else ""
            else:
                text = page.inner_text("body")
            text = re.sub(r"\n{3,}", "\n\n", text).strip()
            return text[:max_chars], f"{len(text)} 字符"
        except Exception as exc:  # noqa: BLE001
            return None, f"读取出错：{str(exc)[:120]}"
        finally:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass

    def shot(self, url, name=""):
        """打开网页并截图。返回图片路径。"""
        page, note = self.open(url)
        if not page:
            return None, note
        out = self.root / f"shot_{name or uuid.uuid4().hex[:6]}.png"
        try:
            page.screenshot(path=str(out), full_page=False)
            return (str(out) if out.exists() else None), "截好了"
        except Exception as exc:  # noqa: BLE001
            return None, f"截图失败：{str(exc)[:120]}"
        finally:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass

    def click(self, url, text_or_selector, by="text"):
        """打开网页并点一个元素。"""
        page, note = self.open(url)
        if not page:
            return False, note
        try:
            if by == "text":
                page.get_by_text(text_or_selector, exact=False).first.click()
            else:
                page.click(text_or_selector)
            time.sleep(1.2)
            return True, "点了"
        except Exception as exc:  # noqa: BLE001
            return False, f"点击失败：{str(exc)[:120]}"
        finally:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass

    def fill(self, url, selector, value):
        """填表单。密码类字段直接拒绝。"""
        low = (str(selector) + " " + str(value)).lower()
        if any(s in low for s in _SECRET_FIELDS):
            return False, "密码/验证码这类我不填，你自己来"
        page, note = self.open(url)
        if not page:
            return False, note
        try:
            page.fill(selector, str(value))
            return True, "填好了"
        except Exception as exc:  # noqa: BLE001
            return False, f"填写失败：{str(exc)[:120]}"
        finally:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass

    def search(self, engine, query, max_chars=1500):
        """用搜索引擎查东西。

        搜索引擎结果页混着大量导航和热搜，直接返回会把有用内容埋掉。
        这里先去掉常见噪音段，再返回。
        """
        from urllib.parse import quote

        engines = {
            "bing": "https://www.bing.com/search?q=",
            "baidu": "https://www.baidu.com/s?wd=",
            "google": "https://www.google.com/search?q=",
            "duckduckgo": "https://duckduckgo.com/html/?q=",
        }
        base = engines.get(str(engine).lower(), engines["baidu"])
        body, note = self.read(base + quote(str(query)), max_chars=max_chars * 3)
        if not body:
            return body, note

        # 去掉结果页的导航噪音：这些行只有菜单名，没有任何信息量
        NOISE = ("跳至内容", "辅助功能反馈", "Rewards", "国内版", "国际版",
                 "网页图片视频", "增值电信业务", "京ICP", "京公网安备",
                 "隐私声明", "法律声明", "百度一下", "百度首页", "搜索工具",
                 "热搜榜", "财经榜", "民生榜", "换一换", "更多", "帮助", "反馈")
        lines = []
        for line in str(body).split("\n"):
            t = line.strip()
            if not t or len(t) < 3:
                continue
            if any(n in t for n in NOISE):
                continue
            lines.append(t)

        # 热搜榜识别：搜索引擎首页通常把热搜堆成一大段连续短标题。
        # 直接按"连续 8 条以上、每行 8~30 字、不含句末标点"整段剔掉。
        def _short_title(s):
            return 6 <= len(s) <= 32 and not any(ch in s for ch in "。.:：；;！!？?")
        kept, run = [], []
        for t in lines:
            if _short_title(t):
                run.append(t)
                continue
            if len(run) <= 7:
                kept.extend(run)
            run = []
            kept.append(t)
        if len(run) <= 7:
            kept.extend(run)

        cleaned = "\n".join(kept)
        return cleaned[:max_chars], note
