"""Visual Tkinter calibration tool for Set 19+ dynamic health bar & popup UI."""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Optional

import cv2
import numpy as np
from PIL import Image, ImageTk

from afk_core import (
    CONFIG_PATH,
    TEMPLATES_DIR,
    UiDetector,
    analyze_health_bar_patch,
    bring_window_to_front,
    capture_client_bgr,
    compute_health_bar_offset,
    crop_norm,
    find_tft_window,
    imread_unicode,
    imwrite_unicode,
    load_config,
    save_config,
)

TARGET_SPECS = [
    ("self_marker", "1. 自己大圆圈里的头像部分（不随扣血变化，追踪排名移动）", "#06b6d4"),
    ("health_bar", "2. 自己右侧整个大圆圈血条（同图框选，自动检测外圈血环）", "#22c55e"),
    ("health_search_area", "3. 右侧血条总搜索范围（可选，不框默认整列搜索）", "#14b8a6"),
    ("exit_game_btn", "4. 阵亡后【现在退出】按钮（全屏自动搜索）", "#ef4444"),
    ("esc_exit_btn", "5. Esc菜单【退出游戏/投降】按钮（血条没了兜底）", "#f59e0b"),
    ("confirm_exit_btn", "6. 退出确认弹窗【确认】按钮（兜底可选）", "#eab308"),
    ("play_again_btn", "7. 结算界面【再玩一次】按钮（可选）", "#3b82f6"),
    ("settlement_next_btn", "8. 结算界面【继续/下一步/跳过】按钮（可选，多页结算用）", "#60a5fa"),
    ("popup_close_1", "9. 大厅遮挡弹窗【关闭/确认/跳过】按钮 1（可选）", "#f43f5e"),
    ("popup_close_2", "10. 大厅遮挡弹窗【关闭/确认/跳过】按钮 2（可选）", "#fb7185"),
    ("popup_close_3", "11. 大厅遮挡弹窗【关闭/确认/跳过】按钮 3（可选）", "#fda4af"),
    ("start_match_btn", "12. 大厅【寻找对局】按钮（接口兜底可选）", "#a855f7"),
    ("accept_btn", "13. 匹配成功【接受】按钮（接口兜底可选）", "#ec4899"),
]
TARGET_LABELS = {k: label for k, label, _ in TARGET_SPECS}
TARGET_COLORS = {k: color for k, _, color in TARGET_SPECS}
REGION_ONLY_KEYS = {"health_search_area"}


class CalibratorApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("云顶纯挂机 - 新 UI 区域校准工具（支持动态血条 + 多弹窗关闭）")
        self.root.geometry("1220x780")

        self.cfg = load_config()
        self.current_bgr: Optional[np.ndarray] = None
        self.photo: Optional[ImageTk.PhotoImage] = None
        self.scale = 1.0
        self.img_offset = (0, 0)

        self.target_var = tk.StringVar(value="self_marker")
        self.status_var = tk.StringVar(
            value="血条会随排名上下移动：请先在同一张对局截图上依次框选【1. 自己血条行固定标识】和【2. 自己的血条条体】。"
        )

        self._drag_start: Optional[tuple[int, int]] = None
        self._drag_rect_id: Optional[int] = None

        self._build_ui()
        self._refresh_region_summary()

    def _build_ui(self) -> None:
        top = ttk.Frame(self.root, padding=8)
        top.pack(fill=tk.X)

        ttk.Label(top, text="校准目标:").pack(side=tk.LEFT, padx=(0, 6))
        self.combo = ttk.Combobox(
            top,
            state="readonly",
            width=46,
            values=[label for _, label, _ in TARGET_SPECS],
        )
        self.combo.current(0)
        self.combo.bind("<<ComboboxSelected>>", self._on_combo_change)
        self.combo.pack(side=tk.LEFT, padx=(0, 10))

        ttk.Button(top, text="立即抓取游戏窗口", command=lambda: self._capture_game(delay_sec=0)).pack(side=tk.LEFT, padx=3)
        ttk.Button(top, text="3秒后抓屏", command=lambda: self._capture_game(delay_sec=3)).pack(side=tk.LEFT, padx=3)
        ttk.Button(top, text="从图片加载...", command=self._load_image_file).pack(side=tk.LEFT, padx=3)
        ttk.Button(top, text="测试当前画面识别", command=self._test_detection).pack(side=tk.LEFT, padx=3)
        ttk.Button(top, text="清除当前项", command=self._clear_current_target).pack(side=tk.LEFT, padx=3)
        ttk.Button(top, text="保存配置", command=self._save_all).pack(side=tk.RIGHT, padx=3)

        body = ttk.Frame(self.root, padding=(8, 0, 8, 8))
        body.pack(fill=tk.BOTH, expand=True)

        self.canvas = tk.Canvas(body, bg="#18181b", highlightthickness=0, cursor="crosshair")
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.canvas.bind("<Configure>", lambda _e: self._redraw_canvas())
        self.canvas.bind("<ButtonPress-1>", self._on_mouse_down)
        self.canvas.bind("<B1-Motion>", self._on_mouse_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_mouse_up)

        right = ttk.Frame(body, width=300, padding=(10, 0, 0, 0))
        right.pack(side=tk.RIGHT, fill=tk.Y)
        right.pack_propagate(False)

        ttk.Label(right, text="已配置区域状态", font=("Microsoft YaHei UI", 10, "bold")).pack(anchor=tk.W, pady=(0, 6))
        self.summary_text = tk.Text(right, height=22, wrap=tk.WORD, font=("Consolas", 9), bg="#f4f4f5")
        self.summary_text.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            right,
            text=(
                "S19 右侧大圆圈血条校准说明:\n"
                "• 右侧大圆圈会随排名上下移动，请在同一张对局图里：\n"
                "  第1项框【大圆圈里面的头像】（不随扣血变短，用于定位你的行）。\n"
                "  第2项框【整个大圆圈外框】（近似正方形即可，程序会自动只检测外圈金色/绿色血环，不被中心头像颜色干扰）。\n"
                "• 阵亡弹出【现在退出】框第4项；Esc设置里的【退出云顶之弈】框第5项做兜底。\n"
                "• 框完点右上角【保存配置】。"
            ),
            justify=tk.LEFT,
            wraplength=280,
        ).pack(anchor=tk.W, pady=(8, 0))

        status_bar = ttk.Label(self.root, textvariable=self.status_var, relief=tk.SUNKEN, anchor=tk.W, padding=(8, 4))
        status_bar.pack(fill=tk.X, side=tk.BOTTOM)

    def _on_combo_change(self, _event: object = None) -> None:
        idx = self.combo.current()
        if 0 <= idx < len(TARGET_SPECS):
            self.target_var.set(TARGET_SPECS[idx][0])
            self._redraw_canvas()

    def _capture_game(self, delay_sec: int = 0) -> None:
        if delay_sec > 0:
            self.status_var.set(f"{delay_sec} 秒后抓取游戏画面，请切换到云顶之弈窗口...")
            self.root.after(delay_sec * 1000, lambda: self._capture_game(0))
            return

        win = find_tft_window()
        if not win:
            messagebox.showerror("未找到游戏窗口", "没有检测到 TFTTencentClient-Win64-Shipping.exe 窗口，请确认云顶之弈已启动。")
            return
        bring_window_to_front(win.hwnd)
        self.root.update_idletasks()
        win = find_tft_window() or win
        if win.minimized or win.width <= 0 or win.height <= 0:
            messagebox.showerror("窗口被最小化", "游戏窗口仍处于最小化状态，请先恢复窗口后再抓取。")
            return

        bgr = capture_client_bgr(win)
        if bgr is None:
            messagebox.showerror("抓屏失败", "无法截取游戏窗口画面。")
            return

        self.current_bgr = bgr
        self.cfg["calibrated_client_size"] = [win.width, win.height]
        self.root.lift()
        self.status_var.set(f"已抓取游戏窗口画面 ({win.width}x{win.height})，请拖拽框选：{TARGET_LABELS[self.target_var.get()]}")
        self._redraw_canvas()

    def _load_image_file(self) -> None:
        path_str = filedialog.askopenfilename(
            title="选择游戏截图",
            filetypes=[("Image files", "*.png *.jpg *.jpeg *.bmp *.webp"), ("All files", "*.*")],
        )
        if not path_str:
            return
        bgr = imread_unicode(Path(path_str))
        if bgr is None:
            messagebox.showerror("读取失败", f"无法读取图片: {path_str}")
            return
        h, w = bgr.shape[:2]
        self.current_bgr = bgr
        self.cfg["calibrated_client_size"] = [w, h]
        self.status_var.set(f"已加载截图 ({w}x{h})，请拖拽框选：{TARGET_LABELS[self.target_var.get()]}")
        self._redraw_canvas()

    def _redraw_canvas(self) -> None:
        self.canvas.delete("all")
        if self.current_bgr is None:
            return
        cw = max(10, self.canvas.winfo_width())
        ch = max(10, self.canvas.winfo_height())
        ih, iw = self.current_bgr.shape[:2]

        scale = min(cw / iw, ch / ih)
        disp_w = max(1, int(round(iw * scale)))
        disp_h = max(1, int(round(ih * scale)))
        ox = (cw - disp_w) // 2
        oy = (ch - disp_h) // 2
        self.scale = scale
        self.img_offset = (ox, oy)

        rgb = cv2.cvtColor(self.current_bgr, cv2.COLOR_BGR2RGB)
        pil_img = Image.fromarray(rgb).resize((disp_w, disp_h), Image.Resampling.LANCZOS)
        self.photo = ImageTk.PhotoImage(pil_img)
        self.canvas.create_image(ox, oy, anchor=tk.NW, image=self.photo)

        regions = self.cfg.get("regions") or {}
        for key, _, color in TARGET_SPECS:
            rect = regions.get(key)
            if not rect or len(rect) != 4:
                continue
            x1 = ox + rect[0] * disp_w
            y1 = oy + rect[1] * disp_h
            x2 = ox + rect[2] * disp_w
            y2 = oy + rect[3] * disp_h
            width = 3 if key == self.target_var.get() else 2
            dash = (5, 3) if key in REGION_ONLY_KEYS else None
            self.canvas.create_rectangle(x1, y1, x2, y2, outline=color, width=width, dash=dash)
            self.canvas.create_text(
                x1 + 4,
                max(oy + 10, y1 - 8),
                text=key,
                fill=color,
                anchor=tk.SW,
                font=("Consolas", 9, "bold"),
            )

    def _canvas_to_norm(self, cx: int, cy: int) -> Optional[tuple[float, float]]:
        if self.current_bgr is None:
            return None
        ih, iw = self.current_bgr.shape[:2]
        disp_w = iw * self.scale
        disp_h = ih * self.scale
        ox, oy = self.img_offset
        nx = max(0.0, min(1.0, (cx - ox) / max(1.0, disp_w)))
        ny = max(0.0, min(1.0, (cy - oy) / max(1.0, disp_h)))
        return nx, ny

    def _on_mouse_down(self, event: tk.Event) -> None:
        if self.current_bgr is None:
            return
        self._drag_start = (event.x, event.y)
        if self._drag_rect_id:
            self.canvas.delete(self._drag_rect_id)
            self._drag_rect_id = None

    def _on_mouse_drag(self, event: tk.Event) -> None:
        if not self._drag_start:
            return
        if self._drag_rect_id:
            self.canvas.delete(self._drag_rect_id)
        color = TARGET_COLORS.get(self.target_var.get(), "#ffffff")
        self._drag_rect_id = self.canvas.create_rectangle(
            self._drag_start[0], self._drag_start[1], event.x, event.y, outline=color, width=2, dash=(4, 2)
        )

    def _on_mouse_up(self, event: tk.Event) -> None:
        if not self._drag_start or self.current_bgr is None:
            return
        sx, sy = self._drag_start
        self._drag_start = None
        if abs(event.x - sx) < 6 or abs(event.y - sy) < 6:
            return

        p1 = self._canvas_to_norm(min(sx, event.x), min(sy, event.y))
        p2 = self._canvas_to_norm(max(sx, event.x), max(sy, event.y))
        if not p1 or not p2:
            return

        rect_norm = [round(p1[0], 5), round(p1[1], 5), round(p2[0], 5), round(p2[1], 5)]
        key = self.target_var.get()
        regions = self.cfg.setdefault("regions", {})
        regions[key] = rect_norm

        if key not in REGION_ONLY_KEYS:
            patch = crop_norm(self.current_bgr, rect_norm)
            tpl_path = TEMPLATES_DIR / f"{key}.png"
            imwrite_unicode(tpl_path, patch)
            if key == "health_bar":
                stats = analyze_health_bar_patch(patch)
                self.cfg["health_baseline"] = stats

        # Auto-compute relative offset between self_marker and health_bar
        offset = compute_health_bar_offset(regions.get("self_marker"), regions.get("health_bar"))
        self.cfg["health_bar_offset"] = offset

        if key == "health_bar":
            st = self.cfg.get("health_baseline") or {}
            self.status_var.set(
                f"已框选 {key}: colored={st.get('colored_ratio', 0):.3f}, 相对偏移={offset}（请点保存配置）"
            )
        elif key == "self_marker":
            self.status_var.set(f"已框选 {key}，相对偏移={offset}（请继续框选第2项 health_bar 或保存配置）")
        else:
            self.status_var.set(f"已框选 {key}（请点保存配置）")

        self._redraw_canvas()
        self._refresh_region_summary()

    def _clear_current_target(self) -> None:
        key = self.target_var.get()
        regions = self.cfg.setdefault("regions", {})
        regions[key] = None
        if key == "health_bar":
            self.cfg["health_baseline"] = None
        self.cfg["health_bar_offset"] = compute_health_bar_offset(regions.get("self_marker"), regions.get("health_bar"))
        tpl_path = TEMPLATES_DIR / f"{key}.png"
        if tpl_path.exists():
            tpl_path.unlink()
        self._redraw_canvas()
        self._refresh_region_summary()
        self.status_var.set(f"已清除 {key} 配置")

    def _test_detection(self) -> None:
        if self.current_bgr is None:
            messagebox.showinfo("提示", "请先抓取游戏窗口或加载一张截图。")
            return
        det = UiDetector(self.cfg)
        lines = []

        ocr_alive, ocr_info = det.check_ocr_self_health(self.current_bgr)
        if ocr_alive is not None:
            lines.append(
                f"OCR血量识别: alive={ocr_alive} hp={ocr_info.get('hp', '未见大号血量')} "
                f"(h={ocr_info.get('height_norm', 0):.3f})"
            )
        ocr_exit = det.ocr_find_keywords(self.current_bgr, ["现在退出", "离开对局", "退出云顶之弈", "再玩一次", "继续", "确认"])
        if ocr_exit:
            lines.append(f"OCR按钮识别: [{ocr_exit[0]}] 原文={ocr_exit[1].text!r} ({ocr_exit[1].score:.2f})")

        bar_rect, track_info = det.locate_dynamic_health_bar_rect(self.current_bgr)
        alive, hstats = det.check_health_bar_alive(self.current_bgr)
        if alive is None:
            lines.append("动态/静态血条: 未配置")
        else:
            mode = "动态追踪(self_marker)" if track_info.get("dynamic_mode") else "固定区域"
            m_score = track_info.get("marker_score")
            m_str = f" marker_score={m_score:.3f}" if m_score is not None else ""
            lines.append(
                f"血条[{mode}]: alive={alive}{m_str} colored={hstats.get('colored_ratio', 0):.4f} "
                f"(thresh={hstats.get('colored_thresh', 0):.4f})"
            )

        btn_thresholds = {
            "exit_game_btn": self.cfg.get("exit_btn_threshold", 0.72),
            "esc_exit_btn": self.cfg.get("esc_exit_threshold", 0.70),
            "confirm_exit_btn": self.cfg.get("confirm_exit_threshold", 0.70),
            "play_again_btn": self.cfg.get("play_again_threshold", 0.65),
            "settlement_next_btn": self.cfg.get("settlement_next_threshold", 0.68),
            "popup_close_1": self.cfg.get("popup_close_threshold", 0.72),
            "popup_close_2": self.cfg.get("popup_close_threshold", 0.72),
            "popup_close_3": self.cfg.get("popup_close_threshold", 0.72),
            "start_match_btn": self.cfg.get("start_match_threshold", 0.72),
            "accept_btn": self.cfg.get("accept_btn_threshold", 0.72),
        }
        for key, thresh in btn_thresholds.items():
            if key.startswith("popup_close_") and not det.has_user_template(key):
                continue
            matched, score, center = det.match_button(self.current_bgr, key, float(thresh))
            cstr = f"({center[0]:.3f}, {center[1]:.3f})" if center else "-"
            lines.append(f"{key}: matched={matched} score={score:.3f} center={cstr}")

        messagebox.showinfo("识别测试结果", "\n".join(lines))

    def _refresh_region_summary(self) -> None:
        self.summary_text.config(state=tk.NORMAL)
        self.summary_text.delete("1.0", tk.END)
        regions = self.cfg.get("regions") or {}
        for key, _, _ in TARGET_SPECS:
            r = regions.get(key)
            tpl_exists = (TEMPLATES_DIR / f"{key}.png").exists()
            status = "已校准" if r else "未校准"
            tpl_flag = " [模板OK]" if (tpl_exists and key not in REGION_ONLY_KEYS) else ""
            self.summary_text.insert(tk.END, f"{key}: {status}{tpl_flag}\n")
        offset = self.cfg.get("health_bar_offset")
        if offset:
            self.summary_text.insert(tk.END, f"\n动态偏移 offset:\n  {offset}\n")
        base = self.cfg.get("health_baseline")
        if base:
            self.summary_text.insert(
                tk.END,
                f"血条基准:\n  colored={base.get('colored_ratio', 0):.4f}\n",
            )
        self.summary_text.config(state=tk.DISABLED)

    def _save_all(self) -> None:
        save_config(self.cfg)
        self.status_var.set(f"配置已保存到 {CONFIG_PATH}")
        messagebox.showinfo("保存成功", f"新 UI 校准配置已保存到:\n{CONFIG_PATH}")


def launch_calibrator() -> None:
    root = tk.Tk()
    CalibratorApp(root)
    root.mainloop()


if __name__ == "__main__":
    launch_calibrator()
