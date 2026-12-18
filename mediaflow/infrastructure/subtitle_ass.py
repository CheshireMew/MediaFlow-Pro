from __future__ import annotations

from mediaflow.domain.exports import SubtitleStyle
from mediaflow.infrastructure.subtitle_font_metrics import ass_font_size_scale


def ass_color(value: str, opacity: float = 1.0) -> str:
    return f"&H{255 - round(opacity * 255):02X}{value[5:7]}{value[3:5]}{value[1:3]}"


def escape_ass_text(text: str) -> str:
    # ASS has no escaped backslash: doubling it still interprets the second
    # backslash in a literal \\N. A zero-width word joiner breaks that escape
    # without changing the visible plain text or the stored subtitle.
    return (text.replace("\\", "\\\u2060").replace("{", r"\{").replace("}", r"\}")
            .replace("\r\n", "\n").replace("\r", "\n").replace("\n", r"\N"))


class AssSubtitleDocument:
    """One frame-based subtitle contract, shared by native previews and exports."""

    def __init__(self, style: SubtitleStyle, width: int, height: int) -> None:
        self.style, self.width, self.height = style, width, height
        scale = height / 540.0
        font_size = max(8, round(style.font_size * scale)) * ass_font_size_scale(
            style.font_family, style.bold, style.italic,
        )
        outline = max(0, round(style.outline_size * scale))
        shadow = max(0, round(style.shadow_size * scale))
        padding = max(0, round(style.background_padding * scale))
        box_width, box_height = width * 0.9, height * 0.25
        box_x = max(0.0, min(width - box_width, width * style.position_x - box_width / 2))
        box_y = max(0.0, min(height - box_height, height * style.position_y - box_height / 2))
        horizontal = {"left": 0, "center": 1, "right": 2}[style.alignment]
        vertical = {"bottom": 0, "center": 1, "top": 2}[style.multiline_alignment]
        alignment = vertical * 3 + horizontal + 1
        inset = padding + outline / 2
        anchor_x = box_x + inset + (box_width - inset * 2) * horizontal / 2
        anchor_y = box_y + inset + (box_height - inset * 2) * (1 - vertical / 2)
        self.margins = (round(box_x), round(width - box_x - box_width), 0)
        family = style.font_family
        if any(character in family for character in "\r\n{}\\"):
            raise ValueError("字幕字体名称包含不能用于字体标记的字符")
        self.position = f"{{\\fn{family}\\an{alignment}\\pos({anchor_x:g},{anchor_y:g})}}"
        fields = (f"Default,{font_size},{ass_color(style.font_color)},&H00FFFFFF,"
                  f"{ass_color(style.outline_color)},{ass_color(style.outline_color)},"
                  f"{-1 if style.bold else 0},{-1 if style.italic else 0},0,0,100,100,0,0")
        background = ass_color(style.background_color, style.background_opacity)
        self.header = (
            "[Script Info]\nScriptType: v4.00+\n"
            f"PlayResX: {width}\nPlayResY: {height}\n"
            "WrapStyle: 0\nScaledBorderAndShadow: yes\nYCbCr Matrix: None\n\n"
            "[V4+ Styles]\n"
            "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,"
            "Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,"
            "Alignment,MarginL,MarginR,MarginV,Encoding\n"
            f"Style: Main,{fields},1,{outline},{shadow},{alignment},0,0,0,1\n"
            f"Style: Background,Default,{font_size},&HFF000000,&HFF000000,{background},{background},"
            f"{-1 if style.bold else 0},{-1 if style.italic else 0},0,0,100,100,0,0,"
            f"3,{padding},0,{alignment},0,0,0,1\n\n"
            "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
        )

    def packets(self, text: str, order: int) -> list[str]:
        left, right, vertical = self.margins
        content = self.position + escape_ass_text(text)
        packets = []
        if self.style.background_enabled and self.style.background_opacity > 0:
            packets.append(f"{order * 2},0,Background,,{left},{right},{vertical},,{content}")
        packets.append(f"{order * 2 + 1},1,Main,,{left},{right},{vertical},,{content}")
        return packets
