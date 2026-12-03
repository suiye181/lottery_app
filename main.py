from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Optional, Dict, Any
from curl_cffi import requests as cffi_requests
from bs4 import BeautifulSoup
import random, itertools, math, json, os, datetime, time

app = FastAPI(title="彩票系统 API 接口", version="2.0")

# 允许跨域，方便 Swagger 或 Web 调试
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

TICKET_FILE = "my_tickets.json"
CACHE_TTL = 1800  # 开奖数据缓存 30 分钟

# 内存缓存结构
_history_cache: Dict[str, Dict[str, Any]] = {
    "ssq": {"updated_at": 0, "list": [], "latest": None, "next_issue": ""},
    "dlt": {"updated_at": 0, "list": [], "latest": None, "next_issue": ""},
}


# ================= 500 彩票网抗风控抓取模块 =================
def fetch_500_history(game: str, force_refresh: bool = False) -> Dict[str, Any]:
    """使用 curl_cffi 抓取 500.com 双色球/大乐透历史开奖数据"""
    if game not in ("ssq", "dlt"):
        raise ValueError("彩种仅支持 ssq 或 dlt")

    now = time.time()
    cache = _history_cache[game]
    if not force_refresh and cache["list"] and (now - cache["updated_at"] < CACHE_TTL):
        return cache

    url = f"https://datachart.500.com/{game}/history/newinc/history.php?limit=100"
    try:
        # 模拟 Chrome TLS 指纹绕过反爬风控
        resp = cffi_requests.get(url, impersonate="chrome", timeout=10)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.content, "html.parser", from_encoding="gb18030")
        tbody = soup.find("tbody", id="tdata")
        if not tbody:
            raise ValueError("未找到开奖数据表格节点")

        items = []
        for tr in tbody.find_all("tr"):
            tds = [td.get_text(strip=True) for td in tr.find_all("td")]
            if len(tds) < 8 or not tds[0].isdigit():
                continue

            issue = tds[0]
            if game == "ssq":
                raw_reds, raw_blues = tds[1:7], tds[7:8]
            else:
                raw_reds, raw_blues = tds[1:6], tds[6:8]

            if all(x.isdigit() for x in raw_reds + raw_blues):
                items.append({
                    "issue": issue,
                    "red": sorted(int(x) for x in raw_reds),
                    "blue": sorted(int(x) for x in raw_blues),
                })

        if not items:
            raise ValueError("解析到的开奖记录为空")

        # 按期号倒序排列，确保第 0 条一定是最新一期
        items.sort(key=lambda x: int(x["issue"]), reverse=True)
        latest = items[0]
        next_issue = str(int(latest["issue"]) + 1)

        _history_cache[game] = {
            "updated_at": now,
            "list": items,
            "latest": latest,
            "next_issue": next_issue,
        }
        return _history_cache[game]

    except Exception as e:
        # 若抓取失败但存在旧缓存，则降级返回旧缓存
        if cache["list"]:
            return cache
        raise RuntimeError(f"抓取 {game} 开奖数据失败: {e}")


# ================= 核心选号引擎 =================
class LotteryEngine:
    def __init__(self, game_type: str = "ssq", history_set: Optional[set] = None):
        self.game_type = game_type
        self.history = history_set or set()
        if game_type == "ssq":
            self.r_pool, self.r_need, self.b_pool, self.b_need = list(range(1, 34)), 6, list(range(1, 17)), 1
        else:
            self.r_pool, self.r_need, self.b_pool, self.b_need = list(range(1, 36)), 5, list(range(1, 13)), 2

    def _is_valid(self, reds: tuple, blues: tuple) -> bool:
        return (reds, blues) not in self.history

    def generate_single(self, count: int = 1):
        res = []
        seen = set()
        while len(res) < count:
            r = tuple(sorted(random.sample(self.r_pool, self.r_need)))
            b = tuple(sorted(random.sample(self.b_pool, self.b_need)))
            if self._is_valid(r, b) and (r, b) not in seen:
                seen.add((r, b))
                res.append({"red": list(r), "blue": list(b)})
        return res


# ================= Pydantic 请求模型 =================
class BetItem(BaseModel):
    mode: str  # "单选" / "复式" / "胆拖"
    red: Optional[List[int]] = None
    blue: List[int]
    dan: Optional[List[int]] = None
    tuo: Optional[List[int]] = None


class OrderRequest(BaseModel):
    game: str      # "ssq" 或 "dlt"
    issue: Optional[str] = None  # 不传则自动填充最新预售期号
    summary: str
    bets: List[BetItem]
    user: str = "admin"


def calc_bet_cost(game: str, bet: BetItem) -> int:
    r_need, b_need = (6, 1) if game == "ssq" else (5, 2)
    if bet.mode == "单选":
        return 2
    if bet.mode == "复式" and bet.red:
        return math.comb(len(bet.red), r_need) * math.comb(len(bet.blue), b_need) * 2
    if bet.mode == "胆拖" and bet.dan and bet.tuo:
        return math.comb(len(bet.tuo), r_need - len(bet.dan)) * math.comb(len(bet.blue), b_need) * 2
    return 2


# ================= API 路由接口 =================
@app.get("/")
def read_root():
    return {"status": "ok", "message": "彩票 API 服务运行正常"}


@app.get("/api/history")
def get_history(
    game: str = Query("ssq", pattern="^(ssq|dlt)$", description="彩种：ssq 或 dlt"),
    limit: int = Query(30, ge=1, le=100, description="返回期数"),
    refresh: bool = Query(False, description="是否强制跳过缓存重新抓取"),
):
    """获取最新一期开奖、下期期号及历史开奖列表"""
    try:
        data = fetch_500_history(game, force_refresh=refresh)
        return {
            "code": 200,
            "game": game,
            "latest": data["latest"],
            "next_issue": data["next_issue"],
            "list": data["list"][:limit],
        }
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.get("/api/generate")
def generate_numbers(
    game: str = Query("ssq", pattern="^(ssq|dlt)$"),
    count: int = Query(5, ge=1, le=50),
):
    """机选单式号码（自动排除近 100 期已开出组合）"""
    history_set = set()
    try:
        hist = fetch_500_history(game)
        history_set = {(tuple(x["red"]), tuple(x["blue"])) for x in hist["list"]}
    except Exception:
        pass  # 即使外网抓取暂时失败，也不影响机选功能

    engine = LotteryEngine(game, history_set)
    results = engine.generate_single(count)
    return {"code": 200, "data": results, "cost": count * 2}


@app.get("/api/tickets")
def get_tickets(
    user: str = "admin",
    game: Optional[str] = Query(None, pattern="^(ssq|dlt)$"),
):
    """获取用户的历史订单（可按彩种筛选）"""
    if not os.path.exists(TICKET_FILE):
        return {"code": 200, "data": []}
    with open(TICKET_FILE, "r", encoding="utf-8") as f:
        records = json.load(f)

    filtered = [
        r for r in records
        if r.get("user", "admin") == user and (game is None or r.get("game") == game)
    ]
    return {"code": 200, "data": list(reversed(filtered))}


@app.post("/api/tickets")
def save_ticket(order: OrderRequest):
    """保存投注订单到 JSON"""
    records = []
    if os.path.exists(TICKET_FILE):
        with open(TICKET_FILE, "r", encoding="utf-8") as f:
            records = json.load(f)

    year = datetime.datetime.now().strftime("%Y")
    max_seq = max(
        [int(r["id"][4:]) for r in records if r.get("id", "").startswith(year)] + [0]
    )
    order_id = f"{year}{(max_seq + 1):03d}"

    issue = order.issue
    if not issue:
        try:
            issue = fetch_500_history(order.game)["next_issue"]
        except Exception:
            issue = "未知期号"

    total_cost = sum(calc_bet_cost(order.game, b) for b in order.bets)

    new_order = {
        "id": order_id,
        "game": order.game,
        "issue": issue,
        "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "total_cost": total_cost,
        "summary": order.summary,
        "prize": 0,
        "status": "未开奖",
        "bets": [bet.model_dump(exclude_none=True) for bet in order.bets],
        "user": order.user,
    }

    records.append(new_order)
    with open(TICKET_FILE, "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=2)

    return {"code": 200, "message": "入库成功", "order_id": order_id, "total_cost": total_cost}
