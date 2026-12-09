from pathlib import Path
import wave

from PIL import Image, ImageDraw


def create_sample(root: Path) -> Path:
    root = Path(root)
    transcript = root / "transcript"
    frames = root / "frames"
    audio = root / "audio"
    for directory in (transcript, frames, audio):
        directory.mkdir(parents=True, exist_ok=True)
    sentences = []
    subtitles = []
    for number in range(24):
        start = number * 5
        end = start + 5
        sentence = (
            f"第{number + 1}步讨论正交基与内积。把信号投影到正交函数，"
            "通过积分求出傅里叶系数。不同基函数的内积为零，同一基函数的内积用于归一化。"
            "先明确积分区间和边界条件，再检查展开式的系数与原函数是否一致。"
        )
        sentences.append(sentence)
        subtitles.append(
            f"{number + 1}\n00:{start // 60:02}:{start % 60:02},000 --> "
            f"00:{end // 60:02}:{end % 60:02},000\n{sentence}\n"
        )
    (transcript / "synthetic.srt").write_text("\n".join(subtitles), encoding="utf-8")
    (transcript / "synthetic.txt").write_text("\n".join(sentences), encoding="utf-8")
    for number in range(6):
        image = Image.new("RGB", (320, 240), (30 * number, 100, 180))
        ImageDraw.Draw(image).text((20, 30), f"Synthetic page {number + 1}", fill="white")
        image.save(frames / f"frame_{number + 1:04}_{number * 20:06}s.jpg")
    with wave.open(str(audio / "synthetic.wav"), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(bytes(16000 * 2 * 6))
    return root
