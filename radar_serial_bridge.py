#!/usr/bin/env python3
"""
AutoBed — Radar Serial Bridge (v15 — Pure Motion State Machine)
======================================================================
แก้ไขปัญหา Presence สวิงทำเขียว-แดงแกว่ง:
  - เลิกใช้ Presence เป็นตัว Trigger เปลี่ยน State
  - ยึดเฉพาะ Push/Circle Gesture เพื่อรีเซ็ตเวลา GREEN
  - unlabelled จะไม่งัดกลับมาเป็น GREEN เด็ดขาดถ้าไม่ได้เริ่มจากการ Push
"""

import argparse
import json
import re
import sys
import time

try:
    import serial
except ImportError:
    print("ยังไม่ได้ติดตั้ง pyserial — รันคำสั่งนี้ก่อน:")
    print("    pip3 install pyserial paho-mqtt --break-system-packages")
    sys.exit(1)

try:
    import paho.mqtt.client as mqtt
except ImportError:
    print("ยังไม่ได้ติดตั้ง paho-mqtt — รันคำสั่งนี้ก่อน:")
    print("    pip3 install pyserial paho-mqtt --break-system-packages")
    sys.exit(1)


DEFAULT_BAUD = 115200
DEFAULT_MQTT_HOST = "127.0.0.1"
DEFAULT_MQTT_PORT = 1884
DEFAULT_OUT_TOPIC = "autobed/bed05/radar_sim"
BED_ID = "05"

LABEL_RE = re.compile(r"label:\s*([A-Za-z_]+)\s*:\s*score:\s*([\d.]+)")
OUTPUT_RE = re.compile(r"Output:\s*([A-Za-z_]+)")


class RadarCycleAccumulator:
    def __init__(self):
        self.scores = {}

    def feed_line(self, line: str):
        m = LABEL_RE.search(line)
        if m:
            label, score = m.group(1), float(m.group(2))
            self.scores[label] = score
            return None

        m = OUTPUT_RE.search(line)
        if m:
            raw_output = m.group(1)
            result = dict(self.scores)
            result["_output_label"] = raw_output
            self.scores.clear()
            return result

        return None


def scores_to_radar_sim(scores: dict) -> dict:
    unlabelled = scores.get("unlabelled", 0.0)
    circle = scores.get("Circle", 0.0)
    push = scores.get("Push", 0.0)

    raw_label = scores.get("_output_label", "unlabelled")

    presence = max(0.0, min(1.0, 1.0 - unlabelled))
    micro = max(0.0, min(1.0, circle))
    macro = max(0.0, min(1.0, max(circle, push)))
    direction = max(0.0, min(1.0, push))

    return {
        "presence": round(presence, 3),
        "micro": round(micro, 3),
        "macro": round(macro, 3),
        "direction": round(direction, 3),
        "raw_label": raw_label,
        "push_score": push,
        "circle_score": circle,
        "unlabelled_score": unlabelled
    }


class StateMachine:
    """
    v17 — สลับจาก Push มาใช้ Circle เป็นสัญญาณหลัก

    เหตุผล: ทดสอบจริงพบว่า Push score มี baseline สูงถาวร (~0.7-0.9) แม้ไม่มี
    อะไรอยู่หน้าเรดาร์เลย ใช้แยกอะไรไม่ได้จริง — ส่วน Circle score นิ่งอยู่ใกล้ 0
    ตลอดเวลาปกติ และกระโดดขึ้นชัดเจนตอนมีมือ/วัตถุขยับเข้าใกล้เรดาร์จริง
    (ยืนยันจากการทดสอบกดมือใกล้เรดาร์) จึงเชื่อถือได้กว่ามาก

    logic โครงสร้างเดิม (จาก v16): default GREEN, ต้องมี Circle สูงต่อเนื่อง
    จริงจังถึงจะล็อกแดง (กันพลิกตัว/กดมือสั้นๆ ครั้งเดียวหลอกเป็นแดง)
    """
    def __init__(self, hold_seconds=8.0, circle_thresh=0.40, sustain_seconds=1.0):
        self.circle_streak_start = None
        self.hold_seconds = hold_seconds
        self.circle_thresh = circle_thresh
        self.sustain_seconds = sustain_seconds
        self.red_latch_until = 0.0

    def update(self, radar: dict) -> dict:
        raw = radar["raw_label"]
        push_score = radar["push_score"]
        circle_score = radar["circle_score"]
        now = time.time()

        is_circle_active = (raw == "Circle") or (circle_score >= self.circle_thresh)

        # ---- นับความต่อเนื่องของ Circle ----
        if is_circle_active:
            if self.circle_streak_start is None:
                self.circle_streak_start = now
        else:
            self.circle_streak_start = None

        circle_duration = (now - self.circle_streak_start) if self.circle_streak_start else 0.0

        # ---- ต้องเจอ Circle ต่อเนื่องจริงจัง (ไม่ใช่แค่แวบเดียว) ก่อนล็อกแดง ----
        if circle_duration >= self.sustain_seconds:
            self.red_latch_until = now + self.hold_seconds

        if now < self.red_latch_until:
            status = "RED"
        elif is_circle_active:
            status = "YELLOW"      # มีการขยับตัว แต่ยังไม่ต่อเนื่องพอจะฟันธงว่าลุก
        else:
            status = "GREEN"       # ไม่มีอะไรผิดปกติ = ปลอดภัย โดย default

        time_left = max(0.0, self.red_latch_until - now) if status == "RED" else 0.0

        return {
            "status": status,
            "hold_left": round(time_left, 1),
            "circle_duration": round(circle_duration, 1),
        }


def main():
    parser = argparse.ArgumentParser(description="AutoBed Radar Bridge (v15 — Pure Motion)")
    parser.add_argument("--port", required=True, help="เช่น COM9 หรือ /dev/tty.usbmodem103")
    parser.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    parser.add_argument("--mqtt-host", default=DEFAULT_MQTT_HOST)
    parser.add_argument("--mqtt-port", type=int, default=DEFAULT_MQTT_PORT)
    parser.add_argument("--topic", default=DEFAULT_OUT_TOPIC)
    parser.add_argument("--hold", type=float, default=8.0, help="เวลาหน่วงสถานะ GREEN (วินาที)")
    args = parser.parse_args()

    print(f"[serial] เปิดพอร์ต {args.port} @ {args.baud} baud ...")
    try:
        ser = serial.Serial(args.port, args.baud, timeout=1)
    except serial.SerialException as e:
        print(f"❌ เปิดพอร์ตไม่ได้: {e}")
        sys.exit(1)

    print(f"[mqtt] เชื่อมต่อ {args.mqtt_host}:{args.mqtt_port} ...")
    
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    except AttributeError:
        client = mqtt.Client()

    try:
        client.connect(args.mqtt_host, args.mqtt_port, keepalive=30)
        client.loop_start()
    except Exception as e:
        print(f"❌ เชื่อมต่อ MQTT ไม่ได้: {e}")
        sys.exit(1)

    acc = RadarCycleAccumulator()
    sm = StateMachine(hold_seconds=args.hold)

    print(f"✅ พร้อมทำงาน — Pure Motion Machine Active ({args.hold}s Hold) ...\n")

    buf = ""
    cycle_count = 0
    try:
        while True:
            chunk = ser.read(256)
            if not chunk:
                continue
            buf += chunk.decode("utf-8", errors="ignore")

            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if not line:
                    continue

                result = acc.feed_line(line)
                if result is None:
                    continue

                cycle_count += 1
                radar = scores_to_radar_sim(result)
                sm_result = sm.update(radar)
                status = sm_result["status"]

                payload = {
                    "bed_id": BED_ID,
                    "status": status,
                    "presence": radar["presence"],
                    "micro": radar["micro"],
                    "macro": radar["macro"],
                    "direction": radar["direction"],
                    "ts": int(time.time() * 1000),
                }
                client.publish(args.topic, json.dumps(payload))

                print(
                    f"#{cycle_count:04d} [{status:6s}] Raw Label: {radar['raw_label']:12s} | "
                    f"Push: {radar['push_score']:.2f} Circle: {radar['circle_score']:.2f} | "
                    f"circle_duration: {sm_result['circle_duration']:.1f}s | RED lock left: {sm_result['hold_left']:04.1f}s"
                )

    except KeyboardInterrupt:
        print("\nหยุดทำงานแล้ว")
    finally:
        ser.close()
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    main()