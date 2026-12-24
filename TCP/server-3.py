import socket
import threading
import time

HOST = "0.0.0.0"
PORT = 50001
MAX_ROOMS = 50
MAX_ROOM_PLAYERS = 3
COUNTDOWN_SECONDS = 15  # 準備完成後，出拳倒數秒數（15 秒）
TIEBREAKER_COUNTDOWN_SECONDS = 15  # 前兩人投票分歧時，猜拳決定的倒數秒數
ROUNDS_PER_SERIES = 10  # 每 10 局做一次階段總結算

VALID_MOVES = {
    "SCISSORS": "剪刀",
    "剪刀": "剪刀",
    "ROCK": "石頭",
    "石頭": "石頭",
    "PAPER": "布",
    "布": "布",
}

ALL_MOVES = ["剪刀", "石頭", "布"]

BEATS = {
    "剪刀": "布",
    "石頭": "剪刀",
    "布": "石頭",
}

clients = {}
clients_lock = threading.Lock()

used_names = set()
names_lock = threading.Lock()

rooms = {}
rooms_lock = threading.Lock()


def send_line(conn, msg: str):
    if conn is None:
        return
    if msg is None:
        msg = ""
    if not msg.endswith("\n"):
        msg += "\n"
    try:
        conn.sendall(msg.encode("utf-8"))
    except Exception:
        pass


def settle_three_player_rps(items):
    """
    items: list of (Player, move_str)，長度為 3。
    回傳 (mode, winners, losers, detail_lines)
    mode:
      - "DRAW_ALL": 三人都出同一拳或三種拳都出現（剪刀、石頭、布各一），本局平手
      - "WIN": 只有兩種拳且符合剪刀石頭布剋制，winners 為贏家清單，losers 為輸家清單
    """
    distinct_moves = {m for _, m in items}
    if len(distinct_moves) in (1, 3):
        moves_str = "、".join(f"{p.name}【{m}】" for p, m in items)
        if len(distinct_moves) == 1:
            reason = f"三人皆出【{next(iter(distinct_moves))}】"
        else:
            reason = "剪刀、石頭、布三種拳都出現，互相制衡"
        return "DRAW_ALL", [], [], [f"本局平手（{reason}）：{moves_str}"]

    m_a, m_b = list(distinct_moves)
    if BEATS[m_a] == m_b:
        win_move, lose_move = m_a, m_b
    else:
        win_move, lose_move = m_b, m_a

    winners = [p for p, m in items if m == win_move]
    losers = [p for p, m in items if m == lose_move]
    win_names = "、".join(p.name for p in winners)
    lose_names = "、".join(p.name for p in losers)
    detail = (
        f"出【{win_move}】的【{win_names}】擊敗出【{lose_move}】的【{lose_names}】！"
        f"（{win_names} 獲勝）"
    )
    return "WIN", winners, losers, [detail]


class Player:
    def __init__(self, conn):
        self.conn = conn
        self.name = None
        self.in_room = None  # room_id or None
        self.buffer = ""
        self.wins = 0
        self.losses = 0
        self.draws = 0
        self.streak = 0  # 目前連勝次數（平手保留連勝，輸掉歸零）


class RPSRoom:
    def __init__(self, room_id: int):
        self.room_id = room_id
        self.players = []          # 房間內參賽玩家（最多 3 人）
        self.choices = {}          # player.name -> "剪刀" | "石頭" | "布"
        self.ready_players = set()   # 準備開始下一局的玩家名稱
        self.round_active = False
        self.round_token = 0
        self.timer_thread = None

        # 階段結算計數（每 10 局做一次階段總結算）
        self.rounds_played_in_block = 0

        # 當第 3 人加入時，詢問原本 2 位玩家是否同意展開三人對戰
        self.awaiting_third_join_approval = False
        self.third_join_votes = {}         # player.name -> bool
        self.pending_third_player = None
        self.existing_two_players = []     # 原本的 2 位玩家（分歧時猜拳決定）

        # 前兩人投票分歧時的猜拳決定狀態
        self.awaiting_tiebreaker_rps = False
        self.tiebreaker_choices = {}       # player.name -> "剪刀" | "石頭" | "布"

    def broadcast_all(self, msg: str):
        for p in list(self.players):
            send_line(p.conn, msg)

    def _cancel_timer_locked(self):
        self.round_token += 1
        self.round_active = False

    def _required_players_count(self) -> int:
        return len(self.players)

    def _start_countdown_locked(self):
        self._cancel_timer_locked()
        req = self._required_players_count()
        if req < 2 or self.awaiting_third_join_approval or self.awaiting_tiebreaker_rps:
            return
        self.ready_players.clear()
        self.choices.clear()
        self.round_active = True
        token = self.round_token
        names = " vs ".join(p.name for p in self.players)
        mode_label = "三人剪刀石頭布" if req == 3 else "雙人剪刀石頭布"
        self.broadcast_all(
            f"=== 新一局開始（{mode_label}：{names}）！請在 {COUNTDOWN_SECONDS} 秒內直接輸入：剪刀 / 石頭 / 布 ==="
        )
        t = threading.Thread(
            target=self._countdown_worker,
            args=(token, COUNTDOWN_SECONDS),
            daemon=True,
        )
        self.timer_thread = t
        t.start()

    def _start_tiebreaker_countdown_locked(self):
        self._cancel_timer_locked()
        if len(self.existing_two_players) < 2 or not self.awaiting_tiebreaker_rps:
            return
        self.tiebreaker_choices.clear()
        self.round_active = True
        token = self.round_token
        p1, p2 = self.existing_two_players[0], self.existing_two_players[1]
        third_name = self.pending_third_player.name if self.pending_third_player else "第三位玩家"

        for p in self.existing_two_players:
            send_line(
                p.conn,
                f"=== 投票意見分歧！猜拳決定要聽誰的 ===\n"
                f"請 {p1.name} 與 {p2.name} 在 {TIEBREAKER_COUNTDOWN_SECONDS} 秒內直接輸入：剪刀 / 石頭 / 布（贏的人決定是否讓 {third_name} 加入）"
            )
        if self.pending_third_player is not None:
            send_line(
                self.pending_third_player.conn,
                f"【等待裁決】{p1.name} 與 {p2.name} 投票意見分歧，正在以剪刀石頭布決定要聽誰的..."
            )

        t = threading.Thread(
            target=self._tiebreaker_countdown_worker,
            args=(token, TIEBREAKER_COUNTDOWN_SECONDS),
            daemon=True,
        )
        self.timer_thread = t
        t.start()

    def _countdown_worker(self, token: int, seconds: int):
        for remaining in range(seconds, 0, -1):
            time.sleep(1)
            with rooms_lock:
                if (
                    token != self.round_token
                    or not self.round_active
                    or len(self.players) < 2
                    or self.awaiting_third_join_approval
                    or self.awaiting_tiebreaker_rps
                ):
                    return
                if remaining in (10, 5, 3, 2, 1):
                    self.broadcast_all(
                        f"【倒數】剩餘 {remaining} 秒，尚未出拳的玩家請盡快輸入：剪刀 / 石頭 / 布！"
                    )

        with rooms_lock:
            if (
                token != self.round_token
                or not self.round_active
                or len(self.players) < 2
                or self.awaiting_third_join_approval
                or self.awaiting_tiebreaker_rps
            ):
                return
            self.round_active = False
            self.broadcast_all("【時間到】15 秒倒數結束，未出拳者系統自動隨機出拳！")
            for idx, p in enumerate(list(self.players)):
                if p.name not in self.choices:
                    auto_move = ALL_MOVES[(int(time.time() * 1000) + idx) % len(ALL_MOVES)]
                    self.choices[p.name] = auto_move
                    send_line(p.conn, f"你未在 15 秒內出拳，系統已自動幫你出【{auto_move}】。")
            if len(self.choices) == len(self.players):
                self._settle_locked()

    def _tiebreaker_countdown_worker(self, token: int, seconds: int):
        for remaining in range(seconds, 0, -1):
            time.sleep(1)
            with rooms_lock:
                if (
                    token != self.round_token
                    or not self.round_active
                    or len(self.existing_two_players) < 2
                    or not self.awaiting_tiebreaker_rps
                ):
                    return
                if remaining in (10, 5, 3, 2, 1):
                    for p in self.existing_two_players:
                        send_line(
                            p.conn,
                            f"【猜拳決定倒數】剩餘 {remaining} 秒，尚未出拳者請盡快輸入：剪刀 / 石頭 / 布！"
                        )

        with rooms_lock:
            if (
                token != self.round_token
                or not self.round_active
                or len(self.existing_two_players) < 2
                or not self.awaiting_tiebreaker_rps
            ):
                return
            self.round_active = False
            for p in self.existing_two_players:
                send_line(p.conn, "【時間到】猜拳決定倒數結束，未出拳者系統自動隨機出拳！")
            for idx, p in enumerate(list(self.existing_two_players)):
                if p.name not in self.tiebreaker_choices:
                    auto_move = ALL_MOVES[(int(time.time() * 1000) + idx) % len(ALL_MOVES)]
                    self.tiebreaker_choices[p.name] = auto_move
                    send_line(p.conn, f"你未在時限內猜拳，系統已自動幫你出【{auto_move}】。")
            if len(self.tiebreaker_choices) == 2:
                self._settle_tiebreaker_locked()

    def _apply_third_join_decision_locked(self, allow: bool, decided_by_winner: Player = None):
        third_p = self.pending_third_player
        self.awaiting_third_join_approval = False
        self.awaiting_tiebreaker_rps = False
        self.third_join_votes.clear()
        self.tiebreaker_choices.clear()
        self.pending_third_player = None
        self.existing_two_players = []
        self.reset_round()

        if allow:
            self.rounds_played_in_block = 0
            names = "、".join(p.name for p in self.players)
            prefix = f"依猜拳贏家【{decided_by_winner.name}】的決定，" if decided_by_winner else "雙方同意！"
            self.broadcast_all(
                f"=== {prefix}正式進入【三人剪刀石頭布】 ===\n"
                f"目前參賽玩家（3/3）：{names}\n"
                f"【暫停】計時已停止，請所有玩家輸入 READY 準備開始下一局！"
            )
        else:
            if third_p and third_p in self.players:
                self.players.remove(third_p)
                third_p.in_room = None
                if decided_by_winner:
                    send_line(
                        third_p.conn,
                        f"前兩人投票分歧，猜拳由【{decided_by_winner.name}】勝出並決定不讓你加入，你已返回大廳。"
                    )
                else:
                    send_line(third_p.conn, "對戰雙方未同意新增第三人，你已返回大廳。")
            if len(self.players) == 2:
                names = " vs ".join(p.name for p in self.players)
                suffix = f"（依猜拳贏家【{decided_by_winner.name}】決定）" if decided_by_winner else ""
                self.broadcast_all(
                    f"維持雙人對戰（{names}）{suffix}。\n"
                    f"【暫停】計時已停止，請雙方輸入 READY 準備開始下一局！"
                )

    def _settle_tiebreaker_locked(self):
        self._cancel_timer_locked()
        if len(self.existing_two_players) < 2:
            self.awaiting_tiebreaker_rps = False
            self.tiebreaker_choices.clear()
            return

        p1, p2 = self.existing_two_players[0], self.existing_two_players[1]
        m1 = self.tiebreaker_choices.get(p1.name)
        m2 = self.tiebreaker_choices.get(p2.name)
        self.tiebreaker_choices.clear()

        if m1 == m2:
            for p in self.existing_two_players:
                send_line(
                    p.conn,
                    f"【猜拳決定】雙方各出【{m1}】，平手！重新猜拳決定（{TIEBREAKER_COUNTDOWN_SECONDS} 秒內輸入：剪刀 / 石頭 / 布）！"
                )
            self._start_tiebreaker_countdown_locked()
            return

        if BEATS[m1] == m2:
            winner, loser = p1, p2
        else:
            winner, loser = p2, p1

        winner_vote = self.third_join_votes.get(winner.name, False)
        winner_choice_str = "同意讓第三人加入" if winner_vote else "不同意（維持雙人對戰）"

        self.broadcast_all(
            f"=== 猜拳決定結果 ===\n"
            f"{p1.name} 出【{m1}】 vs {p2.name} 出【{m2}】\n"
            f"由【{winner.name}】勝出（擊敗 {loser.name}），聽【{winner.name}】的：{winner_choice_str}！"
        )

        self._apply_third_join_decision_locked(winner_vote, decided_by_winner=winner)

    def reset_round(self):
        self._cancel_timer_locked()
        self.choices.clear()
        self.ready_players.clear()

    def _prompt_existing_two_for_third_locked(self, existing_two, new_player: Player):
        self.awaiting_third_join_approval = True
        self.awaiting_tiebreaker_rps = False
        self.third_join_votes.clear()
        self.tiebreaker_choices.clear()
        self.pending_third_player = new_player
        self.existing_two_players = list(existing_two)
        n1, n2 = existing_two[0].name, existing_two[1].name
        send_line(
            new_player.conn,
            f"【提示】你已進入房間 #{self.room_id}（目前 3/3 人），正在等待 {n1} 與 {n2} 確認加入三人對戰..."
        )
        for p in existing_two:
            send_line(
                p.conn,
                f"=== 第三位玩家【{new_player.name}】已加入房間 #{self.room_id}（3/3） ===\n"
                f"是否讓 {new_player.name} 加入成為【三人剪刀石頭布】？\n"
                f"請 {n1} 與 {n2} 輸入：ALLOW（加入三人對戰） 或 REJECT（取消加入，請 {new_player.name} 離房）\n"
                f"（若雙方意見分歧，將以剪刀石頭布猜拳決定要聽誰的！）"
            )

    def _handle_third_join_vote_locked(self, player: Player, allow: bool):
        if self.awaiting_tiebreaker_rps:
            send_line(player.conn, "目前投票已分歧，正在進行猜拳決定要聽誰的，請直接輸入：剪刀 / 石頭 / 布")
            return
        if not self.awaiting_third_join_approval:
            send_line(player.conn, "目前沒有等待確認的第三人加入請求")
            return
        if self.pending_third_player is not None and player == self.pending_third_player:
            send_line(player.conn, "你是新加入的第三位玩家，請等待原本兩位玩家確認")
            return
        if player not in self.existing_two_players:
            send_line(player.conn, "只有原本的兩位玩家可以進行此投票")
            return

        self.third_join_votes[player.name] = allow
        vote_str = "同意加入三人對戰" if allow else "不同意"
        self.broadcast_all(
            f"【確認】{player.name} 選擇：{vote_str}（已確認 {len(self.third_join_votes)}/2）"
        )

        if len(self.third_join_votes) < 2:
            return

        votes = [self.third_join_votes.get(p.name, False) for p in self.existing_two_players]
        if all(votes):
            self._apply_third_join_decision_locked(True)
        elif not any(votes):
            self._apply_third_join_decision_locked(False)
        else:
            # 前兩人意見出現分歧 -> 猜拳決定要聽誰的
            self.awaiting_third_join_approval = False
            self.awaiting_tiebreaker_rps = True
            self._start_tiebreaker_countdown_locked()

    def add_player(self, player: Player):
        if len(self.players) >= MAX_ROOM_PLAYERS:
            return False, f"房間 #{self.room_id} 已滿（上限 {MAX_ROOM_PLAYERS} 人）"

        had_two_before = (len(self.players) == 2)
        existing_two = list(self.players) if had_two_before else []

        if player not in self.players:
            self.players.append(player)

        self.reset_round()

        if had_two_before and len(self.players) == 3:
            self._prompt_existing_two_for_third_locked(existing_two, player)
            return True, "THIRD_JOINED_PROMPT"

        return True, "JOINED"

    def remove_player(self, player: Player):
        was_pending_third = (player == self.pending_third_player)
        if player in self.players:
            self.players.remove(player)
        if player in self.existing_two_players:
            self.existing_two_players.remove(player)
        self.choices.pop(player.name, None)
        self.ready_players.discard(player.name)
        self.third_join_votes.pop(player.name, None)
        self.tiebreaker_choices.pop(player.name, None)

        if was_pending_third:
            self.pending_third_player = None
            self.awaiting_third_join_approval = False
            self.awaiting_tiebreaker_rps = False
            self.third_join_votes.clear()
            self.tiebreaker_choices.clear()
            self.existing_two_players = []
        elif self.awaiting_third_join_approval or self.awaiting_tiebreaker_rps:
            # 原本兩人中有人離開，取消投票/猜拳並讓第三人直接成為正式玩家
            self.pending_third_player = None
            self.awaiting_third_join_approval = False
            self.awaiting_tiebreaker_rps = False
            self.third_join_votes.clear()
            self.tiebreaker_choices.clear()
            self.existing_two_players = []

        self.rounds_played_in_block = 0
        self.reset_round()

        if len(self.players) == 1:
            remaining = self.players[0]
            send_line(remaining.conn, f"其他玩家已離開房間（{player.name} 離開），目前 1/3 人，等待其他玩家加入...")
        elif len(self.players) == 2:
            names = " vs ".join(p.name for p in self.players)
            self.broadcast_all(
                f"【人數變動】{player.name} 離開房間，目前為 2/3 人（{names}）。\n"
                f"【暫停】計時已停止，請雙方輸入 READY 準備開始下一局！"
            )

    def format_scoreboard(self) -> str:
        lines = [f"--- 目前計分板 / 連勝紀錄（{len(self.players)}/{MAX_ROOM_PLAYERS} 人）---"]
        for p in self.players:
            lines.append(
                f"• {p.name}：勝 {p.wins} / 敗 {p.losses} / 和 {p.draws}｜目前連勝：{p.streak}"
            )
        return "\n".join(lines)

    def _settle_locked(self):
        self._cancel_timer_locked()
        if len(self.players) < 2:
            return

        self.rounds_played_in_block += 1
        items = [(p, self.choices[p.name]) for p in self.players if p.name in self.choices]

        if len(items) == 2:
            p1, m1 = items[0]
            p2, m2 = items[1]
            if m1 == m2:
                p1.draws += 1
                p2.draws += 1
                outcome_text = f"平手！雙方各出【{m1}】（連勝維持：{p1.name} {p1.streak} 連勝 / {p2.name} {p2.streak} 連勝）。"
            elif BEATS[m1] == m2:
                p1.wins += 1
                p1.streak += 1
                p2.losses += 1
                p2.streak = 0
                outcome_text = (
                    f"【{p1.name}】出【{m1}】擊敗【{p2.name}】的【{m2}】！"
                    f"{p1.name} 獲勝（目前 {p1.streak} 連勝）！"
                )
            else:
                p2.wins += 1
                p2.streak += 1
                p1.losses += 1
                p1.streak = 0
                outcome_text = (
                    f"【{p2.name}】出【{m2}】擊敗【{p1.name}】的【{m1}】！"
                    f"{p2.name} 獲勝（目前 {p2.streak} 連勝）！"
                )
            moves_summary = f"{p1.name} 出：{m1}\n{p2.name} 出：{m2}"
        else:
            mode, winners, losers, detail_lines = settle_three_player_rps(items)
            moves_summary = "\n".join(f"{p.name} 出：{m}" for p, m in items)
            if mode == "DRAW_ALL":
                for p, _ in items:
                    p.draws += 1
                streak_str = " / ".join(f"{p.name} {p.streak} 連勝" for p, _ in items)
                outcome_text = f"{detail_lines[0]}（連勝維持：{streak_str}）。"
            else:
                winner_ids = {id(p) for p in winners}
                loser_ids = {id(p) for p in losers}
                for p, _ in items:
                    if id(p) in winner_ids:
                        p.wins += 1
                        p.streak += 1
                    elif id(p) in loser_ids:
                        p.losses += 1
                        p.streak = 0
                win_streak_str = "、".join(f"{p.name}（{p.streak} 連勝）" for p in winners)
                outcome_text = f"{detail_lines[0]} 勝者連勝：{win_streak_str}"

        scoreboard_text = self.format_scoreboard()
        round_summary = (
            f"=== 本局結算（本階段第 {self.rounds_played_in_block}/{ROUNDS_PER_SERIES} 局）===\n"
            f"{moves_summary}\n"
            f"{outcome_text}\n"
            f"{scoreboard_text}"
        )
        self.broadcast_all(round_summary)
        self.reset_round()

        if self.rounds_played_in_block >= ROUNDS_PER_SERIES:
            self.rounds_played_in_block = 0
            max_wins = max((p.wins for p in self.players), default=0)
            top_players = [p.name for p in self.players if p.wins == max_wins]
            if len(top_players) == 1:
                winner_prize_text = (
                    f"🏆 第一名：【{top_players[0]}】（勝 {max_wins} 場）\n"
                    f"🎁 獎品：可以獲得一份 PS5！\n"
                    f"📅 領獎日期：3026年1月1號"
                )
            else:
                winner_prize_text = (
                    f"🏆 並列第一名：【{'、'.join(top_players)}】（勝 {max_wins} 場）\n"
                    f"🎁 獎品：第一名的玩家可以獲得一份 PS5！\n"
                    f"📅 領獎日期：3026年1月1號"
                )
            series_summary = (
                f"==============================\n"
                f"【{ROUNDS_PER_SERIES} 局階段總結算】已完成 {ROUNDS_PER_SERIES} 局對戰！\n"
                f"{scoreboard_text}\n"
                f"{winner_prize_text}\n"
                f"=============================="
            )
            self.broadcast_all(series_summary)

        self.broadcast_all("【暫停】計時已停止，所有玩家輸入 READY 準備完成後才會開始下一局！")


def get_or_create_room(room_id: int) -> RPSRoom:
    with rooms_lock:
        if room_id not in rooms:
            rooms[room_id] = RPSRoom(room_id)
        return rooms[room_id]


def pick_default_room() -> int:
    with rooms_lock:
        for rid in range(1, MAX_ROOMS + 1):
            r = rooms.get(rid)
            if r is None or len(r.players) < MAX_ROOM_PLAYERS:
                return rid
    return 1


def leave_current_room(player: Player):
    rid = player.in_room
    if rid is None:
        return
    with rooms_lock:
        room = rooms.get(rid)
        if room:
            room.remove_player(player)
            if not room.players:
                room._cancel_timer_locked()
                rooms.pop(rid, None)
    player.in_room = None


def handle_room_command(player: Player, parts: list):
    cmd = parts[0].upper()
    conn = player.conn
    rid = player.in_room

    with rooms_lock:
        room = rooms.get(rid)
    if not room:
        player.in_room = None
        send_line(conn, "房間不存在，已回到大廳")
        return

    if cmd in ("HELP", "?"):
        send_line(
            conn,
            f"=== 剪刀石頭布 房間 #{rid} 指令（上限 {MAX_ROOM_PLAYERS} 人，倒數 {COUNTDOWN_SECONDS} 秒）===\n"
            "READY                 準備開始下一局（需房內所有玩家皆 READY）\n"
            "剪刀 / 石頭 / 布      直接輸入出拳（或投票分歧時猜拳決定）\n"
            "ALLOW / REJECT        有第 3 人加入時，原 2 位玩家確認是否展開三人對戰\n"
            "SCORE                 查看房間計分板與連勝紀錄\n"
            "PLAYERS               查看房間內玩家\n"
            "LEAVE                 離開房間回大廳\n"
            "========================================================================="
        )
        return

    if cmd == "SCORE":
        with rooms_lock:
            send_line(conn, room.format_scoreboard())
        return

    if cmd == "PLAYERS":
        with rooms_lock:
            names = [p.name for p in room.players]
            send_line(
                conn,
                f"房間 #{rid} 玩家（{len(names)}/{MAX_ROOM_PLAYERS}）：{', '.join(names) if names else '無'}"
            )
        return

    if cmd in ("ALLOW", "YES", "AGREE"):
        with rooms_lock:
            room._handle_third_join_vote_locked(player, True)
        return

    if cmd in ("REJECT", "NO", "DENY"):
        with rooms_lock:
            room._handle_third_join_vote_locked(player, False)
        return

    if cmd == "READY":
        with rooms_lock:
            if room.awaiting_tiebreaker_rps:
                send_line(conn, "目前投票分歧，正在進行猜拳決定要聽誰的，請直接輸入：剪刀 / 石頭 / 布")
                return

            if room.awaiting_third_join_approval:
                send_line(conn, "目前有第三位玩家剛加入，請先由原兩位玩家輸入 ALLOW 或 REJECT 確認")
                return

            if len(room.players) < 2:
                send_line(conn, "目前房間人數還不到 2 人，請等待其他玩家加入")
                return

            if room.round_active:
                send_line(conn, "目前對局正在進行中，請直接輸入：剪刀 / 石頭 / 布")
                return

            if player.name in room.ready_players:
                send_line(conn, "你已經準備好了，正在等待其他玩家輸入 READY...")
                return

            room.ready_players.add(player.name)
            req = len(room.players)
            room.broadcast_all(
                f"【準備】{player.name} 已準備好（{len(room.ready_players)}/{req}）"
            )

            if len(room.ready_players) == req:
                room._start_countdown_locked()
        return

    move = VALID_MOVES.get(cmd)
    if move is not None:
        with rooms_lock:
            # 若目前處於「前兩人投票分歧 -> 猜拳決定要聽誰的」階段
            if room.awaiting_tiebreaker_rps:
                if player not in room.existing_two_players:
                    send_line(conn, "目前正在由原本的兩位玩家進行猜拳決定，請稍候...")
                    return
                if not room.round_active:
                    room._start_tiebreaker_countdown_locked()
                if player.name in room.tiebreaker_choices:
                    send_line(conn, "你這輪猜拳決定已經出拳了，請等待對手出拳或倒數結束")
                    return
                room.tiebreaker_choices[player.name] = move
                send_line(conn, f"你已選擇【{move}】參加猜拳決定，等待對手出拳...")
                if len(room.tiebreaker_choices) == 2:
                    room._settle_tiebreaker_locked()
                return

            if room.awaiting_third_join_approval:
                send_line(conn, "目前有第三位玩家剛加入，請先由原兩位玩家輸入 ALLOW 或 REJECT 確認")
                return

            if len(room.players) < 2:
                send_line(conn, "目前房間人數還不到 2 人，請等待其他玩家加入")
                return

            if not room.round_active:
                send_line(conn, "目前尚未開始新的一局，請所有玩家先輸入 READY 準備！")
                return

            if player.name in room.choices:
                send_line(conn, "你這局已經出拳了，請等待其他玩家出拳或 15 秒倒數結束")
                return

            room.choices[player.name] = move
            send_line(conn, f"你已選擇【{move}】，等待其他玩家出拳...")

            if len(room.choices) == len(room.players):
                room._settle_locked()
        return

    send_line(conn, "未知的房間指令，輸入 HELP 查看房間指令")


def handle_command(player: Player, raw: str):
    conn = player.conn
    parts = raw.strip().split()
    if not parts:
        return
    cmd = parts[0].upper()

    # 1. 設定暱稱
    if cmd == "HELLO":
        if len(parts) != 2:
            send_line(conn, "用法：HELLO <name>")
            return

        new_name = parts[1].strip()
        if not new_name:
            send_line(conn, "名字不能空白")
            return

        with names_lock:
            if new_name in used_names:
                send_line(conn, f"名字已被使用：{new_name}")
                return
            if player.name:
                used_names.discard(player.name)
            used_names.add(new_name)
            player.name = new_name

        send_line(conn, f"歡迎 {player.name}！進入剪刀石頭布伺服器")
        send_line(conn, "輸入 HELP 查看指令")
        return

    if player.name is None:
        send_line(conn, "請先輸入：HELLO <name>")
        return

    # 2. 大廳 HELP
    if cmd in ("HELP", "?") and player.in_room is None:
            send_line(
                conn,
                "==================== 剪刀石頭布大廳 ====================\n"
                "HELLO <name>              設定暱稱\n"
                f"JOIN [ROOM_ID] (1~50)     進入房間（支援 2～3 人剪刀石頭布對戰）\n"
                "SCORE                     查看個人戰績與連勝紀錄\n"
                "WHERE                     顯示目前位置\n"
                "QUIT                      離線\n"
                "=========================================================="
            )
            return

    # 3. 個人戰績與連勝查詢
    if cmd == "SCORE" and player.in_room is None:
        send_line(
            conn,
            f"【{player.name} 個人紀錄】勝 {player.wins} / 敗 {player.losses} / 和 {player.draws}｜目前連勝：{player.streak}"
        )
        return

    # 4. 位置查詢
    if cmd in ("WHERE", "ROOM"):
        pos = "LOBBY" if player.in_room is None else f"RPS #{player.in_room}"
        send_line(conn, f"目前位置：{pos}")
        return

    # 5. 離開房間回大廳
    if cmd == "LEAVE":
        if player.in_room is None:
            send_line(conn, "你目前在大廳中")
            return
        leave_current_room(player)
        send_line(conn, "已離開房間，回到大廳")
        return

    # 6. 離線
    if cmd == "QUIT":
        send_line(conn, "Bye!")
        raise ConnectionResetError("Client requested QUIT")

    # 7. 進入房間（大廳指令 JOIN [ROOM_ID]）
    if cmd == "JOIN" and player.in_room is None:
        room_id = pick_default_room()
        if len(parts) >= 2:
            try:
                room_id = int(parts[1])
            except ValueError:
                send_line(conn, "房號必須是 1~50 的整數")
                return

        if room_id < 1 or room_id > MAX_ROOMS:
            send_line(conn, f"房號範圍只能是 1~{MAX_ROOMS}")
            return

        room = get_or_create_room(room_id)
        with rooms_lock:
            ok, status = room.add_player(player)
            if not ok:
                send_line(conn, status)
                return
            player.in_room = room_id

            names = "、".join(p.name for p in room.players)
            send_line(
                conn,
                f"已進入剪刀石頭布房間 #{room_id}（目前 {len(room.players)}/{MAX_ROOM_PLAYERS} 人：{names}）"
            )
            send_line(conn, "輸入 HELP 查看房間指令")

            if status == "JOINED" and len(room.players) == 2:
                room.broadcast_all("目前房間已有 2 人！可輸入 READY 準備開始，或等待第 3 人加入展開三人對戰。")
        return

    # 8. 若已在房間內，交由房間指令處理
    if player.in_room is not None:
        handle_room_command(player, parts)
        return

    send_line(conn, "未知指令，輸入 HELP 查看可用指令")


def client_thread(conn, addr):
    player = Player(conn)
    with clients_lock:
        clients[conn] = player

    send_line(conn, "歡迎連線到剪刀石頭布 TCP 伺服器")
    send_line(conn, "請先輸入：HELLO <name>")

    try:
        while True:
            data = conn.recv(1024)
            if not data:
                break

            player.buffer += data.decode("utf-8", errors="ignore")
            while "\n" in player.buffer:
                line, player.buffer = player.buffer.split("\n", 1)
                if line.strip():
                    handle_command(player, line)

    except Exception as e:
        print("[ERROR] client_thread:", e)

    finally:
        leave_current_room(player)
        if player.name:
            with names_lock:
                used_names.discard(player.name)
        with clients_lock:
            clients.pop(conn, None)
        try:
            conn.close()
        except Exception:
            pass
        print("[DISCONNECT]", addr)


def main():
    print(f"[SERVER] 剪刀石頭布伺服器啟動於 {HOST}:{PORT}（每房上限 {MAX_ROOM_PLAYERS} 人，倒數 {COUNTDOWN_SECONDS} 秒）")
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((HOST, PORT))
    s.listen()

    while True:
        conn, addr = s.accept()
        threading.Thread(target=client_thread, args=(conn, addr), daemon=True).start()


if __name__ == "__main__":
    main()
