"""Standalone TFT Set 19+ AFK bot: auto-queue, accept, RapidOCR health/UI detection, repeat."""

from __future__ import annotations

import argparse
import random
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np

from afk_core import (
    BASE_DIR,
    QUEUE_NAMES,
    TEMPLATES_DIR,
    LcuSgpClient,
    TftLogWatcher,
    UiDetector,
    analyze_health_bar_patch,
    bring_window_to_front,
    capture_client_bgr,
    click_norm,
    crop_norm,
    find_tft_window,
    is_current_process_admin,
    is_tft_process_elevated,
    is_tft_process_running,
    load_config,
    press_escape,
)

LOG_FILE = BASE_DIR / "afk_tft.log"
IDLE_STATES = {"Frontend", "SoloMode", "SocialMode"}
EOG_STATES = {"EndOfGameInterstitial", "EndOfGameSummary"}
LOADING_STATES = {"Matchmaking", "Reconnect", "InGame"}

EXIT_NOW_KEYWORDS = ["现在退出", "离开对局", "退出对局", "立即退出", "退出游戏"]
ELIMINATION_CONTEXT_KEYWORDS = ["继续观战", "已淘汰", "你获得了", "第1名", "第2名", "第3名", "第4名", "第5名", "第6名", "第7名", "第8名"]
ESC_SURRENDER_KEYWORDS = ["发起投降", "投降", "离开对局", "退出对局"]
ESC_QUIT_CLIENT_KEYWORDS = ["退出云顶之弈"]
CONFIRM_KEYWORDS = ["确认", "确定", "投降", "退出", "是"]
RECONNECT_KEYWORDS = ["重新连接", "重连"]
SETTLEMENT_KEYWORDS = [
    "再玩一次",
    "再来一局",
    "返回大厅",
    "回到大厅",
    "继续",
    "下一步",
    "跳过",
    "领取",
    "知道了",
    "确认",
    "确定",
    "关闭",
]
START_MATCH_KEYWORDS = ["寻找对局", "开始匹配", "开始游戏"]
ACCEPT_KEYWORDS = ["接受", "接受对局", "进入对局", "准备"]


def log(msg: str, level: str = "INFO") -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    short_ts = ts[11:]
    line = f"[{short_ts}] [{level}] {msg}"
    print(line, flush=True)
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > 2 * 1024 * 1024:
            LOG_FILE.write_text("", encoding="utf-8")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] [{level}] {msg}\n")
    except Exception:
        pass


class TftAfkRunner:
    def __init__(self, cfg: dict[str, Any], max_games: int = 0) -> None:
        self.cfg = cfg
        self.max_games = max_games
        self.games_completed = 0
        self.api = LcuSgpClient()
        self.watcher = TftLogWatcher()
        self.detector = UiDetector(cfg)
        self.active_party_id: Optional[str] = None
        self.just_exited_game: bool = False

    def print_banner(self) -> None:
        qid = int(self.cfg.get("queue_id", 1090))
        qname = QUEUE_NAMES.get(qid, f"队列 {qid}")
        ocr_ready = bool(self.cfg.get("use_ocr", True)) and self.detector.ocr.available
        regions = self.cfg.get("regions") or {}
        has_tpl_health = bool(regions.get("health_bar")) or (
            self.detector.has_user_template("self_marker") and bool(regions.get("self_marker"))
        )

        is_admin = is_current_process_admin()
        tft_elev = is_tft_process_elevated()
        log("=" * 62)
        log("云顶之弈 19.1「棱彩音乐盛典」纯挂机脚本已启动（无需阵容 / OCR自动识别）")
        log(f"目标模式: {qname} (queueId={qid}) | 日志文件: {LOG_FILE}")
        log(
            f"识别引擎: OCR={'RapidOCR已启用(免校准)' if ocr_ready else '未启用'} | "
            f"自定义模板血条={'已配置' if has_tpl_health else '未配置(使用OCR自动追踪)'} | "
            f"管理员权限={'是' if is_admin else '否'}"
        )
        if tft_elev and not is_admin:
            log(
                "严重警告：游戏客户端当前以【管理员权限】运行，而本脚本是普通权限，Windows UIPI 会拦截所有鼠标点击！请用【云顶纯挂机工具.bat】或以管理员身份重启脚本！",
                "ERROR",
            )
        if not ocr_ready and not has_tpl_health:
            log("警告：RapidOCR 不可用且未配置自定义区域，请检查依赖或运行【2. 可选UI校准】！", "WARN")
        log("按 Ctrl+C 可随时停止挂机（若正在排队会自动取消队列）。")
        log("=" * 62)

    def _capture_if_ready(self) -> tuple[Optional[Any], Optional[Any]]:
        win = find_tft_window()
        if not win:
            return None, None
        auto_focus = bool(self.cfg.get("auto_focus_for_check", True))
        if win.minimized:
            if not auto_focus:
                return win, None
            bring_window_to_front(win.hwnd)
            win = find_tft_window() or win
            if win.minimized:
                return win, None
        if not win.foreground:
            if auto_focus:
                bring_window_to_front(win.hwnd)
                win = find_tft_window() or win
            # Even if foreground steal was blocked by Windows, try PrintWindow background capture
            frame = capture_client_bgr(win, allow_background=True)
            return win, frame
        frame = capture_client_bgr(win, allow_background=False)
        return win, frame

    def _find_exit_button(self, frame: Any) -> Optional[tuple[str, tuple[float, float]]]:
        """Try OCR first for '现在退出' / '离开对局', then elimination-context '退出', then template."""
        ocr_hit = self.detector.ocr_find_keywords(
            frame,
            EXIT_NOW_KEYWORDS,
            roi_norm=[0.10, 0.15, 0.90, 0.92],
        )
        if ocr_hit:
            kw, item = ocr_hit
            return f"OCR[{kw}:{item.text}@{item.score:.2f}]", item.center

        # If elimination screen text is visible, accept short "退出" button too
        if self.detector.ocr.available and self.cfg.get("use_ocr", True):
            items = self.detector.ocr.read_roi(frame, upscale=(1.5 if frame.shape[0] < 950 else 1.0), min_score=0.50)
            has_elim_ctx = self.detector.ocr.find_keyword(items, ELIMINATION_CONTEXT_KEYWORDS, fuzzy_ratio=0.60) is not None
            if has_elim_ctx:
                short_exit = self.detector.ocr.find_keyword(items, ["现在退出", "退出"], fuzzy_ratio=0.70)
                if short_exit:
                    kw, item = short_exit
                    return f"OCR淘汰[{kw}:{item.text}@{item.score:.2f}]", item.center

        ethresh = float(self.cfg.get("exit_btn_threshold", 0.72))
        ok, score, center = self.detector.match_button(frame, "exit_game_btn", ethresh)
        if ok and center is not None:
            return f"模板[exit_game_btn@{score:.2f}]", center
        return None

    def _dismiss_lobby_popups_once(self, send_esc_fallback: bool = False, click_neutral_fallback: bool = False) -> bool:
        """Click settlement / popup buttons via OCR first, then templates, then neutral click."""
        win, frame = self._capture_if_ready()
        if frame is None or win is None:
            return False

        ocr_hit = self.detector.ocr_find_keywords(frame, SETTLEMENT_KEYWORDS)
        if ocr_hit:
            kw, item = ocr_hit
            log(f"OCR识别到按钮 [{kw}] (原文={item.text!r}, score={item.score:.2f})，点击推进...")
            click_norm(win, item.center[0], item.center[1])
            return True

        pa_thresh = float(self.cfg.get("play_again_threshold", 0.65))
        pa_ok, pa_score, pa_center = self.detector.match_button(frame, "play_again_btn", pa_thresh)
        if pa_ok and pa_center is not None:
            log(f"检测到【再玩一次】按钮 (score={pa_score:.2f})，点击返回房间...")
            click_norm(win, pa_center[0], pa_center[1])
            return True

        sn_thresh = float(self.cfg.get("settlement_next_threshold", 0.68))
        sn_ok, sn_score, sn_center = self.detector.match_button(frame, "settlement_next_btn", sn_thresh)
        if sn_ok and sn_center is not None:
            log(f"检测到结算【继续/下一步】按钮 (score={sn_score:.2f})，点击继续...")
            click_norm(win, sn_center[0], sn_center[1])
            return True

        p_key, p_score, p_center = self.detector.find_any_popup_close(frame)
        if p_key and p_center is not None:
            log(f"检测到遮挡弹窗按钮 [{p_key}] (score={p_score:.2f})，点击关闭...")
            click_norm(win, p_center[0], p_center[1])
            return True

        if click_neutral_fallback and self.cfg.get("post_game_click_to_lobby", True):
            pt = self.cfg.get("post_game_click_point") or [0.5, 0.5]
            log(f"点击结算画面 ({pt[0]:.2f}, {pt[1]:.2f}) 推进回到大厅...")
            click_norm(win, float(pt[0]), float(pt[1]))
            return True

        if send_esc_fallback and self.cfg.get("dismiss_popup_with_esc", True):
            log("尝试发送 Esc 关闭可能阻塞队列的大厅弹窗...")
            press_escape(win)
            return True
        return False

    def _leave_summary_if_needed(self) -> None:
        max_clicks = int(self.cfg.get("post_game_max_clicks", 10))
        interval = float(self.cfg.get("post_game_click_interval_sec", 1.6))
        deadline = time.time() + 45.0
        logged = False
        clicks = 0

        while time.time() < deadline and clicks < max_clicks:
            self.watcher.poll()
            in_eog = self.watcher.lobby_state in EOG_STATES
            clicked = self._dismiss_lobby_popups_once(
                send_esc_fallback=False,
                click_neutral_fallback=in_eog,
            )
            if clicked:
                clicks += 1
                logged = True
                time.sleep(interval)
                continue
            if not in_eog:
                break
            if not logged:
                log(f"当前处于结算阶段 ({self.watcher.lobby_state})，等待/点击回到大厅...")
                logged = True
            time.sleep(1.0)

        if self.just_exited_game:
            extra_clicks = int(self.cfg.get("post_game_extra_clicks", 3))
            if extra_clicks > 0 and self.cfg.get("post_game_click_to_lobby", True):
                log(f"刚结束对局，OCR扫描并清理可能的多页结算/奖励画面（最多 {extra_clicks} 次）...")
                for _ in range(extra_clicks):
                    time.sleep(interval)
                    self.watcher.poll()
                    if self.watcher.lobby_state in ("Matchmaking", "InGame", "Reconnect"):
                        break
                    if not self._dismiss_lobby_popups_once(send_esc_fallback=False, click_neutral_fallback=True):
                        break
            self.just_exited_game = False

    def _wait_for_client_idle(self) -> Optional[str]:
        """Wait for InGame -> summary/lobby; if stuck in Reconnect, return 'LOADING'."""
        timeout = float(self.cfg.get("post_game_settle_timeout_sec", 30))
        deadline = time.time() + timeout
        logged = False
        while time.time() < deadline:
            self.watcher.poll()
            st = self.watcher.lobby_state
            if st == "Reconnect":
                win, frame = self._capture_if_ready()
                if frame is not None and win is not None:
                    rec = self.detector.ocr_find_keywords(frame, RECONNECT_KEYWORDS)
                    if rec:
                        log(f"处于 Reconnect 状态，点击【{rec[0]}】重连...")
                        click_norm(win, rec[1].center[0], rec[1].center[1])
                        return "LOADING"
            elif st != "InGame":
                return None
            if not logged:
                log(f"客户端当前处于 {st} 状态，等待退出对局...")
                logged = True
            time.sleep(1.0)
        if self.watcher.lobby_state == "Reconnect":
            return "LOADING"
        log(f"等待客户端离开对局超时（仍为 {self.watcher.lobby_state}），继续尝试结算与排队", "WARN")
        return None

    def _is_text_box_enabled(self, frame: Any, box_norm: list[float]) -> bool:
        """Check whether button text/border around box_norm is bright (not greyed-out/disabled)."""
        pad_box = [
            max(0.0, box_norm[0] - 0.02),
            max(0.0, box_norm[1] - 0.015),
            min(1.0, box_norm[2] + 0.02),
            min(1.0, box_norm[3] + 0.015),
        ]
        patch = crop_norm(frame, pad_box)
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
        # Active white/gold button text/border has high peak V (> 145); disabled grey has low peak V
        return float(np.percentile(hsv[:, :, 2], 95)) >= 135.0

    def _try_esc_exit(self, win: Any) -> bool:
        """Fallback exit via Esc menu: prefer enabled Surrender/Leave Match, avoid closing whole client unless configured."""
        log("血条已确认消失，尝试按 Esc 打开菜单寻找退局/投降按钮...")
        bring_window_to_front(win.hwnd)
        press_escape(win)
        time.sleep(0.9)

        win = find_tft_window() or win
        frame = capture_client_bgr(win, allow_background=True)
        if frame is None:
            return False

        click_target: Optional[tuple[float, float]] = None
        label = ""
        esc_upscale = 3.0 if frame.shape[0] < 650 else 2.0

        # 1. Check Surrender / Leave Match in Esc settings bottom strip (ensure enabled!)
        ocr_sur = self.detector.ocr_find_keywords(
            frame,
            ESC_SURRENDER_KEYWORDS,
            roi_norm=[0.24, 0.68, 0.72, 0.90],
            upscale=esc_upscale,
        )
        if ocr_sur and self._is_text_box_enabled(frame, ocr_sur[1].box):
            kw, item = ocr_sur
            label = f"OCR[{kw}:{item.text}@{item.score:.2f}]"
            click_target = item.center
        elif self.detector.has_user_template("esc_exit_btn") and (self.cfg.get("regions") or {}).get("esc_exit_btn"):
            thresh = float(self.cfg.get("esc_exit_threshold", 0.70))
            matched, score, center = self.detector.match_button(frame, "esc_exit_btn", thresh)
            if matched and center is not None:
                label = f"模板[esc_exit_btn@{score:.2f}]"
                click_target = center
        elif self.cfg.get("allow_quit_client_fallback", False):
            ocr_quit = self.detector.ocr_find_keywords(
                frame,
                ESC_QUIT_CLIENT_KEYWORDS,
                roi_norm=[0.24, 0.68, 0.72, 0.90],
                upscale=esc_upscale,
            )
            if ocr_quit:
                kw, item = ocr_quit
                label = f"OCR退出客户端[{kw}:{item.text}@{item.score:.2f}]"
                click_target = item.center

        if click_target is None:
            log("Esc 菜单中投降按钮暂未解锁且未见退局按钮，按 Esc 关闭菜单继续等待【现在退出】", "WARN")
            press_escape(win)
            return False

        log(f"点击 Esc 菜单按钮: {label}")
        click_norm(win, click_target[0], click_target[1])
        time.sleep(0.9)

        win = find_tft_window() or win
        frame2 = capture_client_bgr(win, allow_background=True)
        if frame2 is not None:
            c_ocr = self.detector.ocr_find_keywords(
                frame2,
                CONFIRM_KEYWORDS,
                roi_norm=[0.25, 0.25, 0.75, 0.78],
                upscale=2.0,
            )
            if c_ocr:
                ckw, citem = c_ocr
                log(f"OCR识别到确认弹窗 [{ckw}:{citem.text}@{citem.score:.2f}]，点击确认")
                click_norm(win, citem.center[0], citem.center[1])
            elif self.detector.has_user_template("confirm_exit_btn"):
                cthresh = float(self.cfg.get("confirm_exit_threshold", 0.70))
                c_ok, c_score, c_center = self.detector.match_button(frame2, "confirm_exit_btn", cthresh)
                if c_ok and c_center is not None:
                    log(f"点击确认退出按钮 (score={c_score:.2f})")
                    click_norm(win, c_center[0], c_center[1])
        return True

    def _try_accept_via_api_and_ui(self) -> bool:
        """Accept ready check via SGP API, with immediate OCR / template UI backup."""
        api_ok = False
        for acc_try in range(1, 4):
            try:
                self.api.accept_match()
                log("已通过接口自动接受对局")
                api_ok = True
                break
            except Exception as e:
                log(f"接口接受对局失败 (第 {acc_try}/3 次): {e}", "WARN")
                time.sleep(0.4)

        if not api_ok:
            win, frame = self._capture_if_ready()
            if frame is not None and win is not None:
                ocr_acc = self.detector.ocr_find_keywords(
                    frame, ACCEPT_KEYWORDS, roi_norm=[0.20, 0.40, 0.80, 0.92]
                )
                if ocr_acc:
                    kw, item = ocr_acc
                    log(f"OCR兜底检测到【{kw}】(score={item.score:.2f})，点击接受对局")
                    click_norm(win, item.center[0], item.center[1])
                    return True
                if self.detector.has_user_template("accept_btn"):
                    ok, score, center = self.detector.match_button(
                        frame, "accept_btn", float(self.cfg.get("accept_btn_threshold", 0.72))
                    )
                    if ok and center is not None:
                        log(f"模板兜底检测到【接受】按钮 (score={score:.2f})，点击接受")
                        click_norm(win, center[0], center[1])
                        return True
        return api_ok

    def _wait_for_match_to_start(self, party_id: Optional[str]) -> str:
        """Wait in Matchmaking until accepted & joining game server."""
        timeout_min = float(self.cfg.get("queue_timeout_min", 5))
        queue_deadline = time.time() + timeout_min * 60.0 if timeout_min > 0 else float("inf")
        saw_matchmaking = self.watcher.lobby_state == "Matchmaking"
        match_found = False
        join_grace_deadline: Optional[float] = None
        last_ui_accept_check = 0.0

        while True:
            for ev, payload in self.watcher.poll():
                if ev == "client_exit":
                    self.active_party_id = None
                    log("客户端退出，回到 START", "WARN")
                    return "START"
                if ev == "joining_server":
                    self.active_party_id = None
                    log("正在连接游戏服务器...")
                    return "LOADING"
                if ev == "party_event":
                    if payload == "MATCHMAKING":
                        saw_matchmaking = True
                        match_found = False
                        join_grace_deadline = None
                    elif payload == "AFK_CHECK":
                        match_found = True
                        log("找到对局(AFK_CHECK)！正在自动接受...")
                        self._try_accept_via_api_and_ui()
                elif ev == "lobby_state":
                    state, _ = payload
                    if state == "Matchmaking":
                        saw_matchmaking = True
                        join_grace_deadline = None
                    elif state in ("InGame", "Reconnect"):
                        self.active_party_id = None
                        return "LOADING"
                    elif saw_matchmaking and state in IDLE_STATES:
                        if not match_found:
                            self.active_party_id = None
                            log(f"排队被取消（状态回到 {state}），准备重新排队", "WARN")
                            time.sleep(1.5)
                            return "LOBBY"
                        if join_grace_deadline is None:
                            join_grace_deadline = time.time() + 30.0

            # Always scan periodically during Matchmaking in case AFK_CHECK event was delayed/missed
            now = time.time()
            if now - last_ui_accept_check >= 1.5:
                last_ui_accept_check = now
                win, frame = self._capture_if_ready()
                if frame is not None and win is not None:
                    ocr_acc = self.detector.ocr_find_keywords(
                        frame, ACCEPT_KEYWORDS, roi_norm=[0.20, 0.40, 0.80, 0.92]
                    )
                    if ocr_acc:
                        kw, item = ocr_acc
                        log(f"OCR检测到【{kw}】(score={item.score:.2f})，点击接受进入对局")
                        click_norm(win, item.center[0], item.center[1])
                        match_found = True
                    elif self.detector.has_user_template("accept_btn"):
                        ok, score, center = self.detector.match_button(
                            frame, "accept_btn", float(self.cfg.get("accept_btn_threshold", 0.72))
                        )
                        if ok and center is not None:
                            log(f"检测到 UI【接受】按钮 (score={score:.2f})，点击接受")
                            click_norm(win, center[0], center[1])
                            match_found = True

            if join_grace_deadline and now >= join_grace_deadline:
                self.active_party_id = None
                log("接受对局后 30 秒未连入服务器，重新排队", "WARN")
                return "LOBBY"

            if not match_found and now >= queue_deadline:
                log("排队超时，取消排队后重新开始...", "WARN")
                if party_id:
                    try:
                        self.api.stop_matchmaking(party_id)
                    except Exception as e:
                        log(f"取消排队失败: {e}", "WARN")
                self.active_party_id = None
                time.sleep(2.0)
                return "LOBBY"

            time.sleep(0.4)

    def state_start(self) -> str:
        log("等待云顶之弈与英雄联盟客户端就绪...")
        while True:
            if not is_tft_process_running():
                time.sleep(2.0)
                continue
            try:
                self.api.get_tft_party()
                break
            except Exception as e:
                log(f"等待客户端登录/连接: {e}", "WARN")
                time.sleep(3.0)

        self.watcher.initial_scan()
        log(f"客户端日志已连接，当前大厅状态: {self.watcher.lobby_state or '未知'}")

        if self.watcher.lobby_state == "Matchmaking":
            log("检测到当前已在匹配队列中，直接进入接局等待流程")
            return "LOBBY"

        try:
            in_game = self.api.is_in_game()
        except Exception as e:
            log(f"查询 SGP 对局状态失败，改用日志判断: {e}", "WARN")
            in_game = self.watcher.lobby_state in ("InGame", "Reconnect")

        if in_game:
            log("检测到当前已在对局中，直接进入对局等待流程")
            return "LOADING"
        return "LOBBY"

    def state_lobby(self) -> str:
        if not is_tft_process_running():
            log("云顶之弈客户端已关闭，回到启动等待", "WARN")
            return "START"

        self.watcher.poll()
        # If client is already matchmaking (e.g. re-entered or user clicked queue), jump straight to accept loop!
        if self.watcher.lobby_state == "Matchmaking":
            log("客户端已在 Matchmaking 状态，直接等待对局并自动接受...")
            try:
                pid, _ = self.api.get_tft_party()
            except Exception:
                pid = None
            return self._wait_for_match_to_start(pid)

        next_override = self._wait_for_client_idle()
        if next_override:
            return next_override

        self._leave_summary_if_needed()

        self.watcher.poll()
        if self.watcher.lobby_state == "Matchmaking":
            return self._wait_for_match_to_start(None)

        qid = int(self.cfg.get("queue_id", 1090))
        party_id: Optional[str] = None
        for attempt in range(1, 4):
            self.watcher.poll()
            if self.watcher.lobby_state == "Matchmaking":
                return self._wait_for_match_to_start(party_id)
            if self.watcher.lobby_state in ("InGame", "Reconnect"):
                return "LOADING"
            try:
                party_id, _ = self.api.get_tft_party()
                self.api.set_game_mode(party_id, qid)
                log(f"已选择队列: {QUEUE_NAMES.get(qid, qid)} ({qid})")
                break
            except Exception as e:
                log(f"选择队列失败 (第 {attempt}/3 次): {e}", "WARN")
                party_id = None
                self._dismiss_lobby_popups_once(send_esc_fallback=(attempt >= 2))
                time.sleep(1.5)

        if not party_id:
            time.sleep(2.0)
            return "LOBBY"

        dmin = max(0, int(self.cfg.get("queue_random_delay_min_sec", 0)))
        dmax = max(dmin, int(self.cfg.get("queue_random_delay_max_sec", 5)))
        if dmax > 0:
            delay = random.randint(dmin, dmax)
            if delay > 0:
                log(f"随机等待 {delay} 秒后开始匹配...")
                time.sleep(delay)

        self.watcher.poll()
        if self.watcher.lobby_state == "Matchmaking":
            return self._wait_for_match_to_start(party_id)

        started = False
        for attempt in range(1, 5):
            try:
                self.api.start_matchmaking(party_id)
                self.active_party_id = party_id
                started = True
                log("已通过接口开始匹配（不受大厅其他 UI 遮挡影响），等待找到对局...")
                break
            except Exception as e:
                log(f"接口开始匹配失败 (第 {attempt}/4 次): {e}", "WARN")
                self._dismiss_lobby_popups_once(send_esc_fallback=(attempt >= 2))
                time.sleep(1.0)

        if not started:
            for _ in range(2):
                if not self._dismiss_lobby_popups_once():
                    break
                time.sleep(1.0)
            win, frame = self._capture_if_ready()
            if frame is not None and win is not None:
                ocr_sm = self.detector.ocr_find_keywords(frame, START_MATCH_KEYWORDS)
                if ocr_sm:
                    kw, item = ocr_sm
                    log(f"OCR兜底点击【{kw}】(score={item.score:.2f})")
                    click_norm(win, item.center[0], item.center[1])
                    started = True
                elif self.detector.has_user_template("start_match_btn"):
                    ok, score, center = self.detector.match_button(
                        frame, "start_match_btn", float(self.cfg.get("start_match_threshold", 0.72))
                    )
                    if ok and center is not None:
                        log(f"模板兜底点击【寻找对局】(score={score:.2f})")
                        click_norm(win, center[0], center[1])
                        started = True

        if not started:
            time.sleep(3.0)
            return "LOBBY"

        return self._wait_for_match_to_start(party_id)

    def state_loading(self) -> str:
        log("等待对局加载完成...")
        reconnect_click_at = 0.0
        while True:
            for ev, payload in self.watcher.poll():
                if ev == "client_exit":
                    return "START"
                if ev == "game_loaded":
                    log("对局画面加载完成，开始纯挂机监控（不买牌、不上棋子）")
                    time.sleep(2.0)
                    return "IN_GAME"
                if ev == "lobby_state":
                    state, _ = payload
                    if state not in LOADING_STATES:
                        log(f"加载中断，客户端回到 {state}，重新排队", "WARN")
                        return "LOBBY"
            if self.watcher.game_loaded:
                log("对局已加载完成，开始纯挂机监控")
                return "IN_GAME"
            if self.watcher.lobby_state == "Reconnect" and (time.time() - reconnect_click_at) >= 5.0:
                reconnect_click_at = time.time()
                win, frame = self._capture_if_ready()
                if frame is not None and win is not None:
                    rec = self.detector.ocr_find_keywords(frame, RECONNECT_KEYWORDS)
                    if rec:
                        log(f"处于 Reconnect，OCR点击【{rec[0]}】")
                        click_norm(win, rec[1].center[0], rec[1].center[1])
            time.sleep(0.5)

    def state_in_game(self) -> str:
        ingame_start = time.time()
        last_exit_check = 0.0
        last_health_check = 0.0
        runtime_baseline: Optional[dict[str, float]] = None
        saw_health_alive = False
        last_logged_hp: Optional[int] = None
        health_gone_since: Optional[float] = None
        last_exit_click_log = 0.0
        match_finished_at: Optional[float] = None
        match_finished_logged = False

        min_health_wait = float(self.cfg.get("min_ingame_sec_before_health_check", 120))
        health_confirm_sec = float(self.cfg.get("health_gone_confirm_sec", 24.0))
        health_interval = float(self.cfg.get("health_check_interval_sec", 4.0))
        regions = self.cfg.get("regions") or {}
        health_enabled = (
            bool(self.cfg.get("use_ocr", True) and self.detector.ocr.available)
            or bool(regions.get("health_bar"))
            or (self.detector.has_user_template("self_marker") and bool(regions.get("self_marker")))
        )

        while True:
            for ev, payload in self.watcher.poll():
                if ev == "client_exit":
                    log("对局中游戏客户端退出，回到 START", "WARN")
                    return "START"
                if ev == "match_finished":
                    match_finished_at = time.time()
                    if not match_finished_logged:
                        log("收到服务端结算通知，加快退出按钮检测频率...")
                        match_finished_logged = True
                if ev == "lobby_state":
                    state, _ = payload
                    if state == "Reconnect":
                        log("对局掉线进入 Reconnect，进入重连等待...", "WARN")
                        return "LOADING"
                    if state != "InGame":
                        log(f"已退出本局游戏（客户端状态 -> {state}）")
                        self.games_completed += 1
                        self.just_exited_game = True
                        log(f"累计完成挂机对局: {self.games_completed} 局")
                        return "LOBBY"

            if self.watcher.lobby_state == "Reconnect":
                return "LOADING"
            if self.watcher.lobby_state is not None and self.watcher.lobby_state != "InGame":
                log(f"检测到状态已离开 InGame ({self.watcher.lobby_state})")
                self.games_completed += 1
                self.just_exited_game = True
                log(f"累计完成挂机对局: {self.games_completed} 局")
                return "LOBBY"

            now = time.time()
            elapsed = now - ingame_start
            exit_interval = (
                float(self.cfg.get("exit_btn_fast_interval_sec", 1.0))
                if self.watcher.match_finished_seen
                else float(self.cfg.get("exit_btn_check_interval_sec", 4.0))
            )

            need_exit_check = (now - last_exit_check) >= exit_interval
            need_health_check = health_enabled and (now - last_health_check) >= health_interval

            if need_exit_check or need_health_check:
                win, frame = self._capture_if_ready()
                if frame is not None and win is not None:
                    # 1. Check "现在退出" via OCR / template first
                    if need_exit_check:
                        last_exit_check = now
                        hit = self._find_exit_button(frame)
                        if hit is not None:
                            desc, center = hit
                            if (now - last_exit_click_log) >= 8.0:
                                log(f"检测到退局按钮 {desc}，点击退出对局！")
                                last_exit_click_log = now
                            if not click_norm(win, center[0], center[1]):
                                log("点击退局按钮 SendInput 返回失败，可能被 Windows UIPI 拦截（请以管理员身份运行）！", "ERROR")
                            time.sleep(2.0)
                            continue

                    # 2. Capture live template baseline early if custom health_bar configured
                    if (regions.get("health_bar") or regions.get("self_marker")) and runtime_baseline is None and 25.0 <= elapsed <= 180.0:
                        bar_rect, _ = self.detector.locate_dynamic_health_bar_rect(frame)
                        if bar_rect is not None:
                            patch = crop_norm(frame, bar_rect)
                            st = analyze_health_bar_patch(patch)
                            if st["colored_ratio"] >= 0.02 and st["mean_v"] >= 15.0:
                                runtime_baseline = st
                                log(f"已记录本局血条初始基准 (colored={st['colored_ratio']:.3f})")

                    # 3. Monitor health via OCR (or calibrated bar) after grace period
                    if need_health_check and elapsed >= min_health_wait:
                        last_health_check = now
                        alive, hstats = self.detector.check_health_bar_alive(frame, runtime_baseline)
                        if alive is True:
                            if health_gone_since is not None:
                                log("血量/血条恢复可见，重置死亡计时")
                            cur_hp = hstats.get("hp")
                            if isinstance(cur_hp, int) and cur_hp != last_logged_hp:
                                log(f"OCR识别当前血量: {cur_hp}")
                                last_logged_hp = cur_hp
                            saw_health_alive = True
                            health_gone_since = None
                        elif alive is False:
                            if saw_health_alive or elapsed >= max(min_health_wait, 300.0) or (
                                match_finished_at is not None and (now - match_finished_at) >= 10.0
                            ):
                                if health_gone_since is None:
                                    health_gone_since = now
                                    if hstats.get("ocr_mode"):
                                        reason = f"OCR识别HP={hstats.get('hp')}" if hstats.get("hp_found") else "OCR未检测到自己大血量数字"
                                    else:
                                        reason = f"colored={hstats.get('colored_ratio', 0):.4f}"
                                    log(f"检测到自己血条没了 ({reason})，连续确认 {health_confirm_sec:.0f}s 后退局...")
                                elif (now - health_gone_since) >= health_confirm_sec:
                                    log("血条没了确认超时，执行退局操作！")
                                    hit = self._find_exit_button(frame)
                                    if hit is not None:
                                        desc, center = hit
                                        log(f"点击退局按钮 {desc}")
                                        click_norm(win, center[0], center[1])
                                    elif self.cfg.get("auto_exit_via_esc_when_health_gone", True):
                                        self._try_esc_exit(win)
                                    health_gone_since = now - health_confirm_sec + 8.0
                                    time.sleep(2.0)

            time.sleep(0.8)

    def run(self) -> None:
        self.print_banner()
        state = "START"
        try:
            while True:
                if self.max_games > 0 and self.games_completed >= self.max_games:
                    log(f"已完成设定的 {self.max_games} 局挂机，自动退出。")
                    break
                if state == "START":
                    state = self.state_start()
                elif state == "LOBBY":
                    state = self.state_lobby()
                elif state == "LOADING":
                    state = self.state_loading()
                elif state == "IN_GAME":
                    state = self.state_in_game()
                else:
                    state = "START"
                time.sleep(0.3)
        except KeyboardInterrupt:
            log("收到 Ctrl+C，正在安全停止挂机...")
            if self.active_party_id:
                try:
                    self.api.stop_matchmaking(self.active_party_id)
                    log("已自动取消当前排队。")
                except Exception as e:
                    log(f"取消排队失败: {e}", "WARN")


def run_self_test(cfg: dict[str, Any]) -> int:
    log("=== 环境与接口自检 ===")
    log(f"当前脚本管理员权限: {is_current_process_admin()} | TFT 客户端管理员权限: {is_tft_process_elevated()}")
    if is_tft_process_elevated() and not is_current_process_admin():
        log("警告：游戏以管理员权限运行而脚本非管理员，鼠标点击将被系统拦截！", "WARN")
    log(f"TFT 进程运行中: {is_tft_process_running()}")
    win = find_tft_window()
    if win:
        log(f"TFT 窗口: title={win.title!r}, size={win.width}x{win.height}, minimized={win.minimized}")
    else:
        log("TFT 窗口: 当前未检测到可见窗口（无桌面会话或游戏未启动）", "WARN")

    det = UiDetector(cfg)
    log(f"RapidOCR 引擎可用: {det.ocr.available} (use_ocr={cfg.get('use_ocr', True)})")

    watcher = TftLogWatcher()
    watcher.initial_scan()
    log(f"TFT.log 大厅状态: {watcher.lobby_state or '未找到/未知'} (game_loaded={watcher.game_loaded})")

    api = LcuSgpClient()
    try:
        party_id, platform_id = api.get_tft_party()
        in_game = api.is_in_game()
        log(f"LCU/SGP 连接正常: platform={platform_id}, partyId={party_id}, in_game={in_game}")
    except Exception as e:
        log(f"LCU/SGP 连接异常: {e}", "WARN")
        return 1

    regions = cfg.get("regions") or {}
    for k, v in regions.items():
        tpl = TEMPLATES_DIR / f"{k}.png"
        if v or tpl.exists():
            log(f"  自定义项 {k:18s}: region={'已设' if v else '未设'} | template={'有' if tpl.exists() else '无'}")
    return 0


def _ensure_utf8_console() -> None:
    try:
        import ctypes

        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def run_menu() -> int:
    _ensure_utf8_console()
    while True:
        print()
        print("========================================================")
        print("  云顶之弈 19.1 棱彩音乐盛典 纯挂机工具（OCR免校准）")
        print("========================================================")
        print("  [1] 开始纯挂机（普通匹配 1090：自动开排/接局/OCR死后退局）")
        print("  [2] 可选：打开 UI 框选校准工具（OCR已够用，仅作兜底微调）")
        print("  [3] 测试接口、OCR 引擎与日志状态")
        print("  [4] 开始纯挂机（排位赛 1100）")
        print("  [0] 退出")
        print()
        try:
            choice = input("请输入选项编号并回车: ").strip()
        except (EOFError, KeyboardInterrupt):
            return 0

        cfg = load_config()
        if choice == "1":
            cfg["queue_id"] = 1090
            TftAfkRunner(cfg).run()
            input("\n按回车返回菜单...")
        elif choice == "2":
            from afk_calibrate import launch_calibrator

            launch_calibrator()
        elif choice == "3":
            run_self_test(cfg)
            input("\n按回车返回菜单...")
        elif choice == "4":
            cfg["queue_id"] = 1100
            TftAfkRunner(cfg).run()
            input("\n按回车返回菜单...")
        elif choice == "0":
            return 0
        else:
            print("无效选项，请输入 0~4。")


def main() -> int:
    _ensure_utf8_console()
    parser = argparse.ArgumentParser(description="云顶之弈纯挂机自动匹配退局工具")
    parser.add_argument("--menu", action="store_true", help="打开交互菜单")
    parser.add_argument("--calibrate", action="store_true", help="打开可视化 UI 区域校准工具")
    parser.add_argument("--test", action="store_true", help="测试 LCU/SGP 接口、OCR 与日志状态")
    parser.add_argument("--queue", type=int, default=None, help="指定队列 ID (1090=匹配, 1100=排位, 1220=发条鸟)")
    parser.add_argument("--max-games", type=int, default=0, help="最多挂机几局后自动停止 (0=无限)")
    args = parser.parse_args()

    if args.menu:
        return run_menu()

    if args.calibrate:
        from afk_calibrate import launch_calibrator

        launch_calibrator()
        return 0

    cfg = load_config()
    if args.queue is not None:
        cfg["queue_id"] = args.queue

    if args.test:
        return run_self_test(cfg)

    runner = TftAfkRunner(cfg, max_games=args.max_games)
    runner.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
