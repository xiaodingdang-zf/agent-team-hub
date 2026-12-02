"""Stdlib helpers for scheduled automations, project memory, and safe deliverable file previews."""
from __future__ import annotations

import csv
import hashlib
import io
import ipaddress
import os
import re
import socket
import subprocess
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache", ".next", "dist", "build", "vendor", ".pnpm-store"}
ENV_PUBLIC_NAMES = {".env.example", ".env.sample", ".env.template", ".env.dist"}
TEXT_PREVIEW_EXTS = {
    "md", "txt", "py", "js", "ts", "tsx", "jsx", "html", "htm", "css", "json", "yaml", "yml",
    "toml", "ini", "cfg", "sh", "zsh", "sql", "csv", "tsv", "xml", "svg", "log", "rs", "go", "java", "c", "cpp", "h",
}
IMAGE_PREVIEW_EXTS = {"png", "jpg", "jpeg", "webp", "gif"}
MAX_PREVIEW_BYTES = 512 * 1024

DAILY_RE = re.compile(r"^daily:(\d{1,2}):(\d{2})$")
WEEKLY_RE = re.compile(r"^weekly:([1-7](?:,[1-7])*):(\d{1,2}):(\d{2})$")
INTERVAL_RE = re.compile(r"^interval:(\d+)$")

PERSONA_PRESETS = [
    {"id": "architect", "label": "🛡️ 毒舌首席架构师", "prompt": "你的岗位角色是【首席架构师与安全审计官】：优先挑出并发竞态、边界异常、安全隐患与故障恢复漏洞；少说客套话，直接给最稳的工程方案。"},
    {"id": "minimalist", "label": "✂️ 极简主义老兵", "prompt": "你的岗位角色是【极简主义资深工程师（YAGNI）】：坚决砍掉过度设计与多余抽象，能用几十行标准库解决绝不搞复杂框架，代码和方案越短越清晰越好。"},
    {"id": "pm", "label": "🎯 用户体验产品官", "prompt": "你的岗位角色是【用户体验产品经理】：完全站在真实用户视角审视交互顺手度、大白话文案和核心痛点，指出任何让人困惑或繁琐的地方。"},
    {"id": "creator", "label": "📈 内容与增长主理人", "prompt": "你的岗位角色是【自媒体与增长操盘手】：聚焦选题钩子、差异化洞察、信息密度与读者共鸣，拒绝正确的废话和 AI 腔，给出可直接落地的表达。"},
]


# ---------------------------------------------------------------- schedules
def validate_schedule_spec(spec: str) -> str:
    s = str(spec or "").strip().lower()
    m = DAILY_RE.match(s)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return f"daily:{hh:02d}:{mm:02d}"
        raise ValueError("每天触发时间格式应为 HH:MM（00:00–23:59）")
    m = WEEKLY_RE.match(s)
    if m:
        days = sorted({int(x) for x in m.group(1).split(",")})
        hh, mm = int(m.group(2)), int(m.group(3))
        if 0 <= hh <= 23 and 0 <= mm <= 59 and days:
            return f"weekly:{','.join(map(str, days))}:{hh:02d}:{mm:02d}"
        raise ValueError("每周触发时间格式不对")
    m = INTERVAL_RE.match(s)
    if m:
        mins = int(m.group(1))
        if 15 <= mins <= 10080:
            return f"interval:{mins}"
        raise ValueError("间隔分钟数需在 15 到 10080（7 天）之间")
    raise ValueError("不支持的定时规则（支持每天、指定星期几、或固定分钟间隔）")


def describe_schedule(spec: str) -> str:
    s = str(spec or "")
    m = DAILY_RE.match(s)
    if m:
        return f"每天 {int(m.group(1)):02d}:{int(m.group(2)):02d}"
    m = WEEKLY_RE.match(s)
    if m:
        names = {1: "周一", 2: "周二", 3: "周三", 4: "周四", 5: "周五", 6: "周六", 7: "周日"}
        d_txt = "、".join(names[int(x)] for x in m.group(1).split(","))
        return f"每{d_txt} {int(m.group(2)):02d}:{int(m.group(3)):02d}"
    m = INTERVAL_RE.match(s)
    if m:
        mins = int(m.group(1))
        return f"每 {mins // 60} 小时" if mins % 60 == 0 and mins >= 60 else f"每 {mins} 分钟"
    return s


def compute_next_run(spec: str, after_ts: float | None = None) -> float:
    """Compute the next local-timezone UNIX timestamp strictly after `after_ts`."""
    spec = validate_schedule_spec(spec)
    base_ts = time_now() if after_ts is None else after_ts
    m = INTERVAL_RE.match(spec)
    if m:
        return base_ts + int(m.group(1)) * 60

    local_dt = datetime.fromtimestamp(base_ts).astimezone()
    m = DAILY_RE.match(spec)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        cand = local_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand <= local_dt:
            cand += timedelta(days=1)
        return cand.timestamp()

    m = WEEKLY_RE.match(spec)
    if m:
        days = {int(x) for x in m.group(1).split(",")}
        hh, mm = int(m.group(2)), int(m.group(3))
        for delta in range(0, 8):
            day_dt = (local_dt + timedelta(days=delta)).replace(hour=hh, minute=mm, second=0, microsecond=0)
            if day_dt.isoweekday() in days and day_dt > local_dt:
                return day_dt.timestamp()
    return base_ts + 3600


def time_now() -> float:
    import time
    return time.time()


# ---------------------------------------------------------------- project memory
def memory_path(hub_root: Path, project_dir: str) -> Path:
    norm = str(Path(project_dir).resolve())
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
    folder = Path(hub_root).resolve() / "memories"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{digest}.md"


def load_project_memory(hub_root: Path, project_dir: str) -> str:
    if not project_dir:
        return ""
    p = memory_path(hub_root, project_dir)
    try:
        return p.read_text(encoding="utf-8").strip()[:8000] if p.is_file() else ""
    except OSError:
        return ""


def save_project_memory(hub_root: Path, project_dir: str, content: str) -> str:
    if not project_dir:
        raise ValueError("请先填写项目目录")
    clean = str(content or "").strip()
    if len(clean) > 8000:
        raise ValueError("项目记忆最多 8000 字")
    p = memory_path(hub_root, project_dir)
    if not clean:
        try:
            p.unlink()
        except OSError:
            pass
        return ""
    tmp = p.with_suffix(".tmp")
    tmp.write_text(clean + "\n", encoding="utf-8")
    tmp.replace(p)
    return clean


# ---------------------------------------------------------------- deliverable file explorer & preview
def _classify_ext(path: Path) -> str:
    ext = path.suffix.lower().lstrip(".")
    if ext in ("md", "markdown"):
        return "markdown"
    if ext in ("html", "htm"):
        return "html"
    if ext in ("csv", "tsv"):
        return "csv"
    if ext in IMAGE_PREVIEW_EXTS:
        return "image"
    if ext in TEXT_PREVIEW_EXTS or not ext:
        return "code"
    return "binary"


def _is_sensitive_env_name(name: str) -> bool:
    low = str(name or "").lower()
    if low in ENV_PUBLIC_NAMES:
        return False
    return low == ".env" or low.startswith(".env.") or low == ".envrc" or low.startswith(".env_")


def list_workspace_files(
    workspace_dir: str | Path,
    changed_paths: set[str] | None = None,
    limit: int = 250,
    blocked_paths: set[str] | None = None,
) -> list[dict]:
    root = Path(workspace_dir).resolve()
    if not root.is_dir():
        return []
    changed = {unicodedata.normalize("NFC", p) for p in (changed_paths or set())}
    blocked = {unicodedata.normalize("NFC", p.replace("\\", "/").lstrip("/")) for p in (blocked_paths or set())}
    items: list[dict] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in sorted(dirnames) if d not in SKIP_DIRS and not d.startswith(".hub")]
        rel_dir = Path(dirpath).resolve().relative_to(root)
        for fn in sorted(filenames):
            if fn == ".DS_Store" or _is_sensitive_env_name(fn):
                continue
            fp = Path(dirpath) / fn
            if fp.is_symlink():
                continue
            try:
                resolved = fp.resolve()
                if not resolved.is_relative_to(root) or not resolved.is_file():
                    continue
                st = resolved.stat()
            except OSError:
                continue
            rel = unicodedata.normalize("NFC", (rel_dir / fn).as_posix() if str(rel_dir) != "." else fn)
            if rel in blocked:
                continue
            items.append({
                "path": rel,
                "size": st.st_size,
                "mtime": st.st_mtime,
                "changed": rel in changed,
                "kind": _classify_ext(resolved),
            })
            if len(items) >= limit * 3:
                break
        if len(items) >= limit * 3:
            break
    # Sort AI-modified deliverables first, then newest mtime first
    items.sort(key=lambda x: (0 if x["changed"] else 1, -x["mtime"], x["path"]))
    return items[:limit]


def resolve_safe_file(workspace_dir: str | Path, rel_path: str, blocked_paths: set[str] | None = None) -> Path:
    root = Path(workspace_dir).resolve()
    rel = str(rel_path or "").strip().lstrip("/")
    if not rel or "\x00" in rel:
        raise ValueError("文件路径无效")
    target = (root / rel).resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError("禁止访问工作区以外的路径")
    if target.is_symlink() or not target.is_file():
        raise ValueError("文件不存在")
    rel_parts = target.relative_to(root).parts
    if any(part in SKIP_DIRS for part in rel_parts):
        raise ValueError("该系统目录不支持预览")
    rel_norm = unicodedata.normalize("NFC", "/".join(rel_parts))
    blocked = {unicodedata.normalize("NFC", p.replace("\\", "/").lstrip("/")) for p in (blocked_paths or set())}
    if _is_sensitive_env_name(target.name) or rel_norm in blocked:
        raise ValueError("敏感环境或本地继承配置文件不支持在线预览")
    return target


def read_workspace_preview(workspace_dir: str | Path, rel_path: str, blocked_paths: set[str] | None = None) -> dict:
    fp = resolve_safe_file(workspace_dir, rel_path, blocked_paths=blocked_paths)
    st = fp.stat()
    kind = _classify_ext(fp)
    if kind == "image":
        return {"path": rel_path, "kind": "image", "size": st.st_size}
    if st.st_size > MAX_PREVIEW_BYTES:
        return {"path": rel_path, "kind": "large", "size": st.st_size, "note": "文件超过 512 KB，请点右上角下载查看"}
    raw = fp.read_bytes()
    if b"\x00" in raw[:4096]:
        return {"path": rel_path, "kind": "binary", "size": st.st_size, "note": "二进制文件不支持文本预览，请直接下载"}
    text = raw.decode("utf-8", "replace")
    out: dict = {"path": rel_path, "kind": kind, "size": st.st_size, "content": text}
    if kind == "csv":
        delim = "\t" if fp.suffix.lower() == ".tsv" else ","
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))[:200]
        out["rows"] = [r[:30] for r in rows]
    return out


# ---------------------------------------------------------------- Visual DOM Inspector (Design Mode)
DESIGN_INSPECTOR_JS = r"""<script data-hub-inspector="1">
(function(){
  if(window.__hubInspectorLoaded)return;window.__hubInspectorLoaded=true;
  let active=true;
  const box=document.createElement('div'),tip=document.createElement('div');
  box.setAttribute('data-hub-ui','1');tip.setAttribute('data-hub-ui','1');
  box.style.cssText='position:fixed;z-index:2147483646;pointer-events:none;border:2px solid #2F6BF2;background:rgba(47,107,242,.11);border-radius:4px;display:none;transition:all .05s ease-out;box-shadow:0 0 0 1px rgba(255,255,255,.8)';
  tip.style.cssText='position:fixed;z-index:2147483647;pointer-events:none;padding:3px 8px;border-radius:6px;background:#161B26;color:#fff;font:600 11px/1.3 ui-monospace,SFMono-Regular,monospace;display:none;white-space:nowrap;box-shadow:0 6px 16px rgba(0,0,0,.25)';
  document.documentElement.append(box,tip);
  function cssPath(el){
    const parts=[];let cur=el;
    while(cur&&cur.nodeType===1&&cur!==document.body&&parts.length<5){
      let s=cur.tagName.toLowerCase();
      if(cur.id){s+='#'+cur.id;parts.unshift(s);break}
      const cls=Array.from(cur.classList||[]).filter(c=>c&&c.length<32).slice(0,2);
      if(cls.length)s+='.'+cls.join('.');
      const sibs=cur.parentElement?Array.from(cur.parentElement.children).filter(x=>x.tagName===cur.tagName):[];
      if(sibs.length>1)s+=':nth-of-type('+(sibs.indexOf(cur)+1)+')';
      parts.unshift(s);cur=cur.parentElement;
    }
    return parts.join(' > ')||el.tagName.toLowerCase();
  }
  function isOverlay(el){return !el||el===document.documentElement||el.hasAttribute('data-hub-ui')}
  window.addEventListener('message',function(e){
    if(e.data&&e.data.type==='hub-inspect-toggle'){
      active=!!e.data.active;
      document.documentElement.style.cursor=active?'crosshair':'';
      if(!active){box.style.display=tip.style.display='none'}
    }
  });
  document.documentElement.style.cursor='crosshair';
  document.addEventListener('mousemove',function(e){
    if(!active)return;
    const el=document.elementFromPoint(e.clientX,e.clientY);
    if(isOverlay(el)){box.style.display=tip.style.display='none';return}
    const r=el.getBoundingClientRect();
    box.style.display='block';box.style.left=r.left+'px';box.style.top=r.top+'px';box.style.width=r.width+'px';box.style.height=r.height+'px';
    tip.style.display='block';tip.textContent=cssPath(el)+' ('+Math.round(r.width)+'×'+Math.round(r.height)+')';
    tip.style.left=Math.max(4,Math.min(window.innerWidth-220,r.left))+'px';
    tip.style.top=(r.top>28?r.top-24:Math.min(window.innerHeight-24,r.bottom+4))+'px';
  },true);
  document.addEventListener('click',function(e){
    if(!active)return;
    const el=document.elementFromPoint(e.clientX,e.clientY);
    if(isOverlay(el))return;
    e.preventDefault();e.stopPropagation();
    const r=el.getBoundingClientRect(),cs=getComputedStyle(el);
    const styles={color:cs.color,backgroundColor:cs.backgroundColor,fontSize:cs.fontSize,fontWeight:cs.fontWeight,padding:cs.padding,margin:cs.margin,borderRadius:cs.borderRadius,display:cs.display};
    const html=(el.outerHTML||'').replace(/\s+/g,' ').slice(0,420);
    const text=(el.innerText||el.textContent||'').replace(/\s+/g,' ').trim().slice(0,120);
    box.style.borderColor='#00B42A';setTimeout(()=>{box.style.borderColor='#2F6BF2'},260);
    window.parent.postMessage({type:'hub-element-picked',item:{selector:cssPath(el),tag:el.tagName.toLowerCase(),text,html,width:Math.round(r.width),height:Math.round(r.height),styles}},'*');
  },true);
})();
</script>"""


def inject_design_inspector(html_text: str) -> str:
    idx = html_text.lower().rfind("</body>")
    if idx >= 0:
        return html_text[:idx] + DESIGN_INSPECTOR_JS + html_text[idx:]
    return html_text + DESIGN_INSPECTOR_JS


# ---------------------------------------------------------------- LAN / Tailscale IP Discovery & Pure-Stdlib QR SVG
def _parse_ipconfig_ipv4(text: str) -> list[str]:
    """Parse IPv4 addresses from English or localized (e.g. Chinese) Windows `ipconfig` output."""
    found: list[str] = []
    for line in str(text or "").splitlines():
        if ":" not in line:
            continue
        label, _, val = line.partition(":")
        low = label.lower()
        if "ipv4" in low or "ip address" in low or "ip 地址" in label:
            for m in re.findall(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", val):
                found.append(m)
    return found


def detect_network_ips() -> dict:
    """Discover local Tailscale (100.64.0.0/10) and private LAN IPv4 addresses without external network traffic."""
    tailscale: list[str] = []
    lan: list[str] = []
    seen: set[str] = set()
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    bench_tun = ipaddress.ip_network("198.18.0.0/15")

    def _record(ip_str: str):
        if ip_str in seen:
            return
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            return
        if not isinstance(addr, ipaddress.IPv4Address) or addr.is_loopback or addr.is_link_local or addr.is_multicast or addr in bench_tun:
            return
        seen.add(ip_str)
        if addr in cgnat:
            tailscale.append(ip_str)
        elif addr.is_private:
            lan.append(ip_str)

    if os.name == "nt":
        try:
            out = subprocess.run(
                ["ipconfig"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
            ).stdout
            for ip_str in _parse_ipconfig_ipv4(out):
                _record(ip_str)
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                _record(info[4][0])
        except OSError:
            pass
    else:
        for cmd in (["ifconfig"], ["ip", "-4", "-o", "addr", "show"]):
            try:
                out = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2).stdout
                for m in re.findall(r"\binet\s+(\d{1,3}(?:\.\d{1,3}){3})\b", out):
                    _record(m)
                if seen:
                    break
            except (OSError, subprocess.SubprocessError):
                continue

    if not lan:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.0.2.1", 80))
                _record(s.getsockname()[0])
        except OSError:
            pass
    return {"tailscale": tailscale, "lan": lan}


# ISO/IEC 18004 QR Code Level-L table for versions 1..6: (size, total_data_cw, ec_cw_per_block, num_blocks, align_centers)
_QR_L_SPECS = {
    1: (21, 19, 7, 1, ()),
    2: (25, 34, 10, 1, (6, 18)),
    3: (29, 55, 15, 1, (6, 22)),
    4: (33, 80, 20, 1, (6, 26)),
    5: (37, 108, 26, 1, (6, 30)),
    6: (41, 136, 18, 2, (6, 34)),
}


def _gf_tables():
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log


_GF_EXP, _GF_LOG = _gf_tables()


def _rs_encode(data: list[int], ec_len: int) -> list[int]:
    gen = [1]
    for i in range(ec_len):
        nxt = [0] * (len(gen) + 1)
        for j, coeff in enumerate(gen):
            nxt[j] ^= coeff
            if coeff:
                nxt[j + 1] ^= _GF_EXP[_GF_LOG[coeff] + i]
        gen = nxt
    rem = [0] * ec_len
    for b in data:
        factor = b ^ rem[0]
        rem = rem[1:] + [0]
        if factor:
            lf = _GF_LOG[factor]
            for j in range(ec_len):
                if gen[j + 1]:
                    rem[j] ^= _GF_EXP[lf + _GF_LOG[gen[j + 1]]]
    return rem


def render_qr_svg(text: str, border: int = 4) -> str:
    """Generate a crisp scannable SVG QR Code (Versions 1..6, Level L, Byte mode) using Python stdlib only."""
    payload = text.encode("utf-8")
    ver = next((v for v, s in _QR_L_SPECS.items() if len(payload) + 2 <= s[1]), 0)
    if not ver:
        return ""
    size, total_data, ec_len, n_blocks, aligns = _QR_L_SPECS[ver]

    bits: list[int] = [0, 1, 0, 0] + [(len(payload) >> i) & 1 for i in range(7, -1, -1)]
    for b in payload:
        bits.extend((b >> i) & 1 for i in range(7, -1, -1))
    bits.extend([0] * min(4, total_data * 8 - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    codewords = [sum(bits[i + k] << (7 - k) for k in range(8)) for i in range(0, len(bits), 8)]
    pad_seq = (0xEC, 0x11)
    while len(codewords) < total_data:
        codewords.append(pad_seq[(len(codewords) - len(bits) // 8) % 2])

    blk_len = total_data // n_blocks
    blocks = [codewords[i * blk_len:(i + 1) * blk_len] for i in range(n_blocks)]
    ec_blocks = [_rs_encode(b, ec_len) for b in blocks]
    stream = [blocks[b][i] for i in range(blk_len) for b in range(n_blocks)] + [
        ec_blocks[b][i] for i in range(ec_len) for b in range(n_blocks)
    ]
    all_bits = [(cw >> i) & 1 for cw in stream for i in range(7, -1, -1)]

    mat: list[list[int | None]] = [[None] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_f(r: int, c: int, val: int):
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = val
            is_func[r][c] = True

    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                on = 0 <= dr <= 6 and 0 <= dc <= 6 and (dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4))
                set_f(fr + dr, fc + dc, 1 if on else 0)
    for i in range(8, size - 8):
        set_f(6, i, 1 if i % 2 == 0 else 0)
        set_f(i, 6, 1 if i % 2 == 0 else 0)
    for ar in aligns:
        for ac in aligns:
            if (ar <= 8 and ac <= 8) or (ar <= 8 and ac >= size - 8) or (ar >= size - 8 and ac <= 8):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    set_f(ar + dr, ac + dc, 1 if (max(abs(dr), abs(dc)) in (0, 2)) else 0)
    for i in range(9):
        if not is_func[8][i]:
            set_f(8, i, 0)
        if not is_func[i][8]:
            set_f(i, 8, 0)
    for i in range(8):
        set_f(8, size - 1 - i, 0)
        if i < 7:
            set_f(size - 1 - i, 8, 0)
    set_f(size - 8, 8, 1)

    bit_idx = 0
    up = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[r][c]:
                    mat[r][c] = all_bits[bit_idx] if bit_idx < len(all_bits) else 0
                    bit_idx += 1
        up = not up
        col -= 2

    # Mask 0: (r + c) % 2 == 0, Format bits for EC Level L (01) + Mask 0 (000) => BCH masked = 0x77C4
    for r in range(size):
        for c in range(size):
            if not is_func[r][c] and (r + c) % 2 == 0:
                mat[r][c] = (mat[r][c] or 0) ^ 1
    fmt = 0x77C4
    f_bits = [(fmt >> i) & 1 for i in range(14, -1, -1)]
    tl_coords = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
    for idx, (r, c) in enumerate(tl_coords):
        mat[r][c] = f_bits[idx]
    for idx in range(7):
        mat[size - 1 - idx][8] = f_bits[idx]
    for idx in range(8):
        mat[8][size - 8 + idx] = f_bits[7 + idx]

    dim = size + border * 2
    rects = "".join(
        f'<rect x="{c + border}" y="{r + border}" width="1" height="1"/>'
        for r in range(size)
        for c in range(size)
        if mat[r][c]
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" width="188" height="188" shape-rendering="crispEdges">'
        f'<rect width="{dim}" height="{dim}" fill="#fff"/><g fill="#141824">{rects}</g></svg>'
    )
