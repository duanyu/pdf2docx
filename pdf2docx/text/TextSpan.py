'''Text Span object based on PDF raw dict extracted with ``PyMuPDF``.

Data structure for Span refer to
this `link <https://pymupdf.readthedocs.io/en/latest/textpage.html>`_::

    {
        # raw dict
        ---------------------------
        'bbox': (x0,y0,x1,y1),
        'color': sRGB
        'font': fontname,
        'size': fontsize,
        'flags': fontflags,
        'chars': [ chars ],

        # added dict
        ----------------------------
        'text': text,
        'style': [
            {
                'type': int,
                'color': int,
                'uri': str    # for hyperlink
            },
            ...
        ]
    }
'''

import fitz, math, re
from docx.shared import Pt, RGBColor
from docx.oxml.ns import qn
from .Char import Char
from ..common.Element import Element, near_text_baseline
from ..common.share import (RectType, rgb_value, rgb_component, decode)
from ..common import constants
from ..common import docx
from ..shape.Shape import Shape
from latex2word import LatexToWordElement
from lxml import etree

def to_wps(latex, double_font_size):
    latex = latex.replace('xmlns:mml="http://www.w3.org/1998/Math/MathML"', 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"')
    # 设置字号、字体，使其在wps中可以呈现
    latex = latex.replace('<m:t>', f'<w:rPr><w:rFonts w:ascii="Cambria Math" w:hAnsi="Cambria Math"/><w:sz w:val="{double_font_size}"/></w:rPr><m:t>')
    # 左对齐
    latex = latex.replace('<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math" xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">', '<m:oMathPara xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math" xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><m:oMathParaPr><m:jc m:val="left"/></m:oMathParaPr><m:oMath>')
    latex += "</m:oMathPara>"
    return latex


def math_italic_to_ascii(text: str) -> str:
    result = []
    for ch in text:
        code = ord(ch)

        # 数学斜体小写 a-z
        if 0x1D44E <= code <= 0x1D467:
            result.append(chr(code - 0x1D44E + ord('a')))

        # 数学斜体大写 A-Z
        elif 0x1D434 <= code <= 0x1D44D:
            result.append(chr(code - 0x1D434 + ord('A')))

        # 数学斜体小写希腊字母
        elif 0x1D6FC <= code <= 0x1D715:
            result.append(chr(code - 0x1D6FC + 0x03B1))  # α 起始

        # 数学斜体大写希腊字母
        elif 0x1D6E2 <= code <= 0x1D6FB:
            result.append(chr(code - 0x1D6E2 + 0x0391))  # Α 起始

        else:
            result.append(ch)

    return "".join(result)

class TextSpan(Element):
    '''Object representing text span.'''
    def __init__(self, raw:dict=None):
        raw = raw or {}
        self.color = raw.get('color', 0)
        self.flags = raw.get('flags', 0)

        # filter empty chars
        chars = [Char(c) for c in raw.get('chars', [])] # type: list[Char]
        # ignore replacement character, see issue#256
        self.chars = [char for char in chars if char.c not in ('', '\ufffd')]
        self._text = raw.get('text', '') # not an original key from PyMuPDF

        # font metrics
        # line_height is the standard single line height used in relative line spacing,
        # while exact line spacing is used when line_height==-1 by default.
        self.font = decode(raw.get('font', '')) # in case unicode in font name
        self.size = raw.get('size', 12.0)
        self.ascender = raw.get('ascender', 1.0)
        self.descender = raw.get('descender', 0.0)
        self.line_height = raw.get('line_height', 1.3 * self.size)  # not an original key；默认1.3

        self.valid_white_space = raw.get('valid_white_space', False)

        # introduced attributes
        # a list of dict: { 'type': int, 'color': int }
        self.style = raw.get('style', [])

        # char spacing between adjacent two chars -> pdf operador Tc
        # positive to expand space, otherwise condense
        # just an attribute placeholder: not used yet
        self.char_spacing = raw.get('char_spacing', 0.0)

        # 支持展示公式
        self.is_equation = raw.get("is_equation", False)

        # init text span element
        super().__init__(raw)

        # in rare case, the font is unamed, so change font and update bbox accordingly
        if self.chars and 'UNNAMED' in self.font.upper():
            self._change_font_and_update_bbox(constants.DEFAULT_CHINESE_FONT_NAME)

    @property
    def text(self):
        '''Get span text. Note joining chars is in a higher priority.'''
        return ''.join([char.c for char in self.chars]) if self.chars else self._text

    @text.setter
    def text(self, value):
        '''Set span text directly in case no chars are stores, e.g. restored from json.'''
        self._text = value

    def cal_bbox(self):
        '''Calculate bbox based on contained instances.'''
        bbox = fitz.Rect()
        for char in self.chars: bbox |= char.bbox
        return bbox

    @property
    def is_valid_line_height(self): return self.line_height!=-1


    def _update_bbox_by_size(self):
        # 根据font size来调整bbox（有些字母异常高，会影响排版）；只考虑左到右排列文字
        buff = max((self.line_height - self.size)/2.0, 0.0)
        x0, y0, x1, y1 = self.bbox
        y1 = y0+self.size+buff

        self.update_bbox((x0, y0, x1, y1))

        for char in self.chars:
            x0, _, x1, _ = char.bbox
            char.update_bbox((x0, y0, x1, y1))

    def _change_font_and_update_bbox(self, font_name:str):
        '''Set new font, and update font size, span/char bbox accordingly.

        It's generally used for span with unnamed fonts.
        See this `issue <https://github.com/pymupdf/PyMuPDF/issues/642>`_.

        In corner case, where the PDF file containing unnamed and not embedded fonts, the span bbox
        extracted from ``PyMuPDF`` is not correct. ``PyMuPDF`` provides feature to replace these
        unnamed fonts with specified fonts, then extract correct bbox from the updated PDF. Since we
        care less about the original PDF itself but its layout, the idea here is to set a default
        font for text spans with unnamed fonts, and estimate the updated bbox with method from
        ``fitz.TextWriter``.

        Args:
            font_name (str): Font name.
        '''
        # set new font property
        self.font = font_name

        # compute text length under new font with that size
        if font_name == 'SimSun':
            font = constants.DEFAULT_CHINESE_FONT_OBJ
            line_height_factor = 1.3
        else:
            font = fitz.Font(fontname=font_name)
            line_height_factor = 1.3

        new_length = font.text_length(self.text, fontsize=self.size)
        if new_length > self.bbox.width:
            self.size *= self.bbox.width / new_length

        # estimate occupied rect when added with TextWriter
        x0, y0, x1, y1 = self.bbox
        tw = fitz.TextWriter((0, 0, x1, y1))
        rect, _ = tw.append(
            self.chars[0].origin, # the bottom left point of the first character
            self.text,
            font=font,
            fontsize=self.size
        )

        # update span bbox
        # - x-direction: use original horizontal range
        # - y-direction: centerline defined by estimated vertical range, and height by font size
        buff = (rect.height-self.size)/2.0
        y0 = rect.y0 + buff
        y1 = rect.y1 - buff
        self.update_bbox((x0, y0, x1, y1))

        # update contained char bbox
        for char in self.chars:
            x0, _, x1, _ = char.bbox
            char.update_bbox((x0, y0, x1, y1))

        # 给定默认line height，避免exact line sapcing排版（会有砍头现象，不利于编辑）
        self.line_height = line_height_factor * self.size

    def add(self, char:Char):
        '''Add char and update bbox accordingly.'''
        self.chars.append(char)
        self.union_bbox(char)

    def lstrip(self):
        '''Remove blanks at the left side, but keep one blank.'''
        original_text = self.text
        if not original_text.startswith(' '*2): return False

        # keep one blank
        num_blanks = len(original_text) - len(original_text.lstrip())
        self.chars = self.chars[num_blanks-1:]
        self.update_bbox(rect=self.cal_bbox())
        return True


    def rstrip(self):
        '''Remove blanks at the right side, but keep one blank.'''
        original_text = self.text
        if not original_text.endswith(' '*2): return False

        # keep one blank
        num_blanks = len(original_text) - len(original_text.rstrip())
        self.chars = self.chars[:1-num_blanks]
        self.update_bbox(rect=self.cal_bbox())
        return True


    def store(self):
        res = super().store()
        res.update({
            'color': self.color,
            'font': self.font,
            'size': self.size,
            'line_height': self.line_height, 
            'flags': self.flags,
            'text': self.text,
            'style': self.style,
            'char_spacing': self.char_spacing,
            "is_equation": self.is_equation
        }) # not storing chars for space saving
        return res


    def plot(self, page, color:tuple): super().plot(page, stroke=color, fill=color, width=0)


    def split(self, rect:Shape, horizontal:bool=True):
        """Split span with the intersection: span-intersection-span.

        Args:
            rect (Shape): Target shape to split this text span.
            horizontal (bool, optional): Text direction. Defaults to True.

        Returns:
            list: Split text spans.
        """
        # any intersection in this span?
        # NOTE: didn't consider the case that an underline is out of a span
        intsec = rect.bbox & self.bbox

        # no, then add this span as it is
        # Note the case bool(intsec)=True but intsec.get_area()=0
        if intsec.is_empty:
            # 贴着基线的下划线与字形框只共边，按横向重叠继续拆 span。
            if not (horizontal and near_text_baseline(self.bbox, rect.bbox)):
                return [self]
            x0 = max(self.bbox.x0, rect.bbox.x0)
            x1 = min(self.bbox.x1, rect.bbox.x1)
            if x1 <= x0:
                return [self]
            intsec = fitz.Rect(x0, self.bbox.y0, x1, self.bbox.y1)

        # yes, then split spans:
        # - add new style to the intersection part
        # - keep the original style for the rest
        split_spans = [] # type: list[TextSpan]

        # expand the intersection area, e.g. for strike through line,
        # the intersection is a `line`, i.e. a rectangle with very small height,
        # so expand the height direction to span height
        if horizontal:
            intsec.y0 = self.bbox.y0
            intsec.y1 = self.bbox.y1
        else:
            intsec.x0 = self.bbox.x0
            intsec.x1 = self.bbox.x1

        # calculate chars in the format rectangle
        # combine an index with enumerate(), so the second element is the char
        f = lambda items: items[1].contained_in_rect(rect, horizontal)
        index_chars = list(filter(f, enumerate(self.chars)))

        # then we get target chars in a sequence
        pos = index_chars[0][0] if index_chars else -1 # start index -1 if nothing found
        length = len(index_chars)
        pos_end = max(pos+length, 0) # max() is used in case: pos=-1, length=0

        # split span with the intersection: span-intersection-span
        # left part if exists
        if pos > 0:
            if horizontal:
                bbox = (self.bbox.x0, self.bbox.y0, intsec.x0, self.bbox.y1)
            else:
                bbox = (self.bbox.x0, intsec.y1, self.bbox.x1, self.bbox.y1)
            split_span = self.copy().update_bbox(bbox)
            split_span.chars = self.chars[0:pos]
            split_spans.append(split_span)

        # middle intersection part if exists
        if length > 0:
            bbox = (intsec.x0, intsec.y0, intsec.x1, intsec.y1)
            split_span = self.copy().update_bbox(bbox)
            split_span.chars = self.chars[pos:pos_end]            
            split_span._parse_text_format(rect, horizontal)  # update style
            split_spans.append(split_span)

        # right part if exists
        if pos_end < len(self.chars):
            if horizontal:
                bbox = (intsec.x1, self.bbox.y0, self.bbox.x1, self.bbox.y1)
            else:
                bbox = (self.bbox.x0, self.bbox.y0, self.bbox.x1, intsec.y0)
            split_span = self.copy().update_bbox(bbox)
            split_span.chars = self.chars[pos_end:]
            split_spans.append(split_span)

        return split_spans


    def _parse_text_format(self, rect:Shape, horizontal:bool=True):
        """Parse text style based on the position to a rect shape.

        Args:
            rect (Shape): Target rect shape representing potential text style.
            horizontal (bool, optional): Horizontal text direction. Defaults to True.

        Returns:
            bool: Parsed text style successfully or not.
        """

        # Skip table border/shading
        if rect.equal_to_type(RectType.BORDER) or rect.equal_to_type(RectType.SHADING):
            return False

        # set hyperlink
        if rect.equal_to_type(RectType.HYPERLINK):
            self.style.append({
                'type': rect.type,
                'color': rect.color,
                'uri': rect.uri
            })
            return True

        # considering text direction
        idx = 1 if horizontal else 0

        # recognize text format based on rect and the span it applying to
        # region height
        h_rect = rect.bbox[idx+2] - rect.bbox[idx]
        h_span = self.bbox[idx+2] - self.bbox[idx]

        # distance to span bottom border
        d = abs(self.bbox[idx+2] - rect.bbox[idx])

        # highlight: both the rect height and overlap must be large enough
        if h_rect >= 0.5*h_span:
            # In general, highlight color isn't white
            if rect.color != rgb_value((1,1,1)) and \
                self.get_main_bbox(rect, constants.FACTOR_MAJOR):
                rect.type = RectType.HIGHLIGHT

        # near to bottom of span? yes, underline
        elif d <= 0.25*h_span:
            rect.type = RectType.UNDERLINE

        # near to center of span? yes, strike-through-line
        elif 0.35*h_span < d < 0.75*h_span:
            rect.type = RectType.STRIKE

        # check rect type again
        if not rect.is_determined: return False

        style =  {
            'type': rect.type,
            'color': rect.color
        }
        self.style.append(style)

        return True


    def intersects(self, rect):
        '''Create new TextSpan object with chars contained in given bbox.

        Args:
            rect (fitz.Rect): Target bbox.
        '''
        # add span directly if fully contained in bbox
        if rect.contains(self.bbox):
            return self.copy()

        # no intersection
        if not rect.intersects(self.bbox):
            return TextSpan()

        # further check chars in span
        span = self.copy()
        span.chars.clear()
        span.update_bbox((0.0,0.0,0.0,0.0))

        for char in self.chars:
            if char.get_main_bbox(rect, constants.FACTOR_A_HALF): # contains at least a half part
                span.chars.append(char)
                span.union_bbox(char)

        return span


    def make_docx(self, paragraph):
        '''Add text span to a docx paragraph, and set text style, e.g.
        font, color, underline, hyperlink, etc.

        .. note::
            Hyperlink and its style is parsed separately from pdf. For instance, regarding a general
            hyperlink with an underline, the text and uri is parsed as hyperlink itself, while the
            underline is treated as a normal text style.
        '''
        # Create hyperlink in particular, otherwise add a run directly
        for style in self.style:
            if style['type']==RectType.HYPERLINK.value and self.text.strip():
                docx_run = docx.add_hyperlink(paragraph, style['uri'], self.text)
                break
        else:
            if self.is_equation:
                # 公式的话，从latex -> word/wps 公式
                try:
                    latex_to_word = LatexToWordElement(self.text)
                    latex_to_word_element = latex_to_word.element()
                    # 兼容wps
                    new_omml = to_wps(latex_to_word._omml, math.floor(self.size*2))
                    # print(new_omml)
                    new_etree = etree.fromstring(new_omml)
                    paragraph._element.append(new_etree)
                    # print('\n\n')
                except:
                    docx_run = paragraph.add_run(math_italic_to_ascii(self.text))
            else:
                # 否则是纯文本；加上math italic to ascii的逻辑，防止公式在wps中错误展示
                # 行尾填空用不换行空格单独成段，并按 PDF 里的宽度拉开，避免下划线停在文字上。
                text = math_italic_to_ascii(self.text)
                split_at = len(text)
                while split_at and text[split_at - 1] == '\u00a0':
                    split_at -= 1
                body, pads = text[:split_at], text[split_at:]
                docx_run = None
                # 竖排里 wmode=0 的半角字（如 2024）是侧的，汉字保持正向。
                # 拆成一字一个 run，并补上字距，否则侧过来的字高大于步进，会叠在一起。
                line = self.parent
                stack_chars = bool(body) and len(body) > 1 and \
                    getattr(line, 'is_top_to_bottom', False) and not line.glyphs_upright
                pieces = list(body) if stack_chars else ([body] if body else [])
                for index, piece in enumerate(pieces):
                    docx_run = paragraph.add_run(piece)
                    self._set_text_format(docx_run)
                    space = self.char_spacing or 0.0
                    if stack_chars:
                        space += self._sideways_gap(index)
                    if space:
                        docx.set_char_spacing(docx_run, space)
                if pads:
                    pad_run = paragraph.add_run(pads)
                    self._set_text_format(pad_run)
                    self._stretch_fill_spaces(pad_run, len(pads))
                return

        # set text style, e.g. font, underline and highlight
        if not self.is_equation:
            self._set_text_format(docx_run)

        # set charters spacing
        if self.char_spacing:
            docx.set_char_spacing(docx_run, self.char_spacing)

    def _sideways_gap(self, index):
        '''Extra advance for a sideways half-width character in vertical text.

        The PDF steps these glyphs by about half an em, but the rotated glyph
        is about one em tall, so the default advance makes them overlap.
        '''
        if not self.chars or index < 0 or index >= len(self.chars):
            return 0.0
        this = self.chars[index]
        if index + 1 < len(self.chars):
            step = abs(self.chars[index + 1].bbox.y0 - this.bbox.y0)
        else:
            step = this.bbox.height
        return round(max(self.size - step, 0.0), 1)


    def _stretch_fill_spaces(self, docx_run, count):
        '''Match the fill-space run to the width those spaces occupy in the PDF.'''
        if count <= 0 or len(self.chars) < count:
            return
        target = sum(char.bbox.width for char in self.chars[-count:])
        if target > 1:
            # 锁到 PDF 横线的宽度。全角不换行空格会被压回这条宽度，半角则刚好铺满。
            docx.set_fit_text(docx_run, target, fit_id=id(self) % 100000)


    def _set_text_format(self, docx_run):
        '''Set text format for ``python-docx.run`` object.'''
        # set style
        # https://python-docx.readthedocs.io/en/latest/api/text.html#docx.text.run.Font

        # basic font style
        # line['flags'] is an integer, encoding bool of font properties:
        # bit 0: superscripted (2^0)
        # bit 1: italic (2^1)
        # bit 2: serifed (2^2)
        # bit 3: monospaced (2^3)
        # bit 4: bold (2^4)
        docx_run.superscript = bool(self.flags & 2**0)
        docx_run.italic = bool(self.flags & 2**1)
        docx_run.bold = bool(self.flags & 2**4)

        # font name
        font_name = self.font
        docx_run.font.name = font_name
        docx_run._element.rPr.rFonts.set(qn('w:eastAsia'), font_name) # for CJK characters
        docx_run.font.color.rgb = RGBColor(*rgb_component(self.color))

        # font size
        # NOTE: only x.0 and x.5 is accepted in docx, so set character scaling accordingly
        # if the font size doesn't meet this condition.
        # font_size = round(self.size*2)/2.0
        font_size = math.floor(self.size*2)/2.0 # 改为向下取
        docx_run.font.size = Pt(font_size)

        # adjust by set scaling
        scale = self.size / (font_size or self.size or 1)
        if abs(scale-1.0)>=0.01:
            docx.set_char_scaling(docx_run, scale)

        # font style parsed from PDF rectangles:
        # e.g. highlight, underline, strike-through-line
        for style in self.style:

            t = style['type']
            # Built-in method is provided to set highlight in python-docx,but supports only
            # limited colors; so, set character shading instead if out of highlight color scope.
            if t==RectType.HIGHLIGHT.value:
                docx.set_char_shading(docx_run, style['color'])

            # underline set with built-in method `font.underline` has a same color with text.
            # so, try to set a different color with xml if necessary
            elif t==RectType.UNDERLINE.value:
                if self.color==style['color']:
                    docx_run.font.underline = True
                else:
                    docx.set_char_underline(docx_run, style['color'])

            # same color with text for strike line
            elif t==RectType.STRIKE.value:
                docx_run.font.strike = True
