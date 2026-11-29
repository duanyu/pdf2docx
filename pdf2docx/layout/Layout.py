'''Document layout depends on Blocks and Shapes.

**Layout** here refers to the content and position of text, image and table. The target is to convert
source blocks and shapes to a *flow layout* that can be re-created as docx elements like paragraph and
table. In addition to ``Section`` and ``Column``, ``TableBlock`` is used to maintain the page layout .
So, detecting and parsing table block is the principle steps.

The prerequisite work is done before this step:

1. Clean up source blocks and shapes in Page level, e.g. convert source blocks to ``Line`` level,
   because the block structure determined by ``PyMuPDF`` might be not reasonable.
#. Parse structure in document level, e.g. page header/footer.
#. Parse Section and Column layout in Page level.

The page layout parsing idea:

1. Parse table layout in Column level.
    (a) Detect explicit tables first based on shapes.
    (#) Then, detect stream tables based on original text blocks and parsed explicit tables.
    (#) Move table contained blocks (lines or explicit table) to associated cell-layout.
#. Parse paragraph in Column level.
    (a) Detect text blocks by combining related lines.
    (#) Parse paragraph style, e.g. text format, alignment
#. Calculate vertical spacing based on parsed tables and paragraphs.
#. Repeat above steps for cell-layout in parsed table level.
'''

from abc import (ABC, abstractmethod)
from ..text.Line import Line
from ..common import constants
from ..common.Element import Element
from ..shape.Shapes import Shapes


class Layout(Element, ABC):
    '''Blocks and shapes structure and formats.'''

    def __init__(self, bbox=None):
        ''' Initialize layout. Note that layout bbox must be set explicitly,
        rather than calculated automatically from contained blocks and shapes.'''
        from .Blocks import Blocks # avoid import conflicts
        from ..table.TablesConstructor import TablesConstructor

        raw = {'bbox': bbox} if bbox else {}
        super().__init__(raw)

        # Blocks representing text/table contents.
        self.blocks = Blocks(parent=self)

        # Shapes representing table border, shading and text style like underline, highlight.
        self.shapes = Shapes(parent=self)

        # table builder
        self._table_parser = TablesConstructor(parent=self) # table parser


    @property
    @abstractmethod    
    def working_bbox(self):
        '''Working bbox of current Layout.'''


    def store(self):
        '''Store parsed layout in dict format.'''
        res = super().store() # Element
        res.update({
            'blocks': self.blocks.store(),
            'shapes': self.shapes.store()
        })
        return res


    def restore(self, data:dict):
        '''Restore Layout from parsed results.'''
        self.update_bbox(data.get('bbox', (0,)*4))
        self.blocks.restore(data.get('blocks', []))
        self.shapes.restore(data.get('shapes', []))
        return self


    def assign_blocks(self, blocks:list):
        '''Add blocks (line or table block) to this layout.

        Args:
            blocks (list): a list of text line or table block to add.

        .. note::
            If a text line is partly contained, it must deep into span -> char.
        '''
        for block in blocks: self._assign_block(block)


    def assign_shapes(self, shapes:list):
        '''Add shapes to this cell.

        Args:
            shapes (list): a list of Shape instance to add.
        '''
        # add shape if contained in cell
        for shape in shapes:
            if self.working_bbox.intersects(shape.bbox): self.shapes.append(shape)


    def parse(self, **settings):
        '''Parse layout.

        Args:
            settings (dict): Layout parsing parameters.
        '''
        if not self.blocks: return

        # parse tables
        self._parse_table(**settings)
        # parse paragraphs
        self._parse_paragraph(**settings)

        # parse sub-layout, i.e. cell layouts under table block
        for block in filter(lambda e: e.is_table_block, self.blocks):
            block.parse(**settings)

        # 单元格解析完再嵌套，避免外框的单元格把已经解析好的内表再解析一遍。
        self._nest_sparse_frame_tables()


    def _assign_block(self, block):
        '''Add block (line or table block) to this layout.'''
        # add block directly if fully contained in cell
        if self.contains(block, threshold=constants.FACTOR_MAJOR):
            self.blocks.append(block)

        # deep into line span if any intersection
        elif isinstance(block, Line) and self.bbox.intersects(block.bbox):
            self.blocks.append(block.intersects(self.bbox))


    def _nest_sparse_frame_tables(self):
        '''Put a lattice table into the 1x1 frame that wraps it.

        A page or section frame is only a few edges, so it parses as one cell,
        while the real table inside is a separate block. Nesting keeps the outer
        border and the inner grid together.
        '''
        tables = [block for block in self.blocks
                  if block.is_table_block and block.is_lattice_table_block]
        frames = [block for block in tables
                  if block.num_rows == 1 and block.num_cols == 1]
        frames.sort(key=lambda block: block.bbox.get_area())
        consumed = set()
        for frame in frames:
            if id(frame) in consumed:
                continue
            inners = [block for block in tables
                      if block is not frame and id(block) not in consumed
                      and frame.bbox.contains(block.bbox)]
            if not inners:
                continue
            cell = None
            for row in frame:
                for item in row:
                    if item:
                        cell = item
                        break
                if cell:
                    break
            if cell is None:
                continue
            nested = list(cell.blocks)
            nested.extend(inners)
            nested.sort(key=lambda block: block.bbox.y0)
            cell.blocks.reset(nested)
            # 间距是嵌表之前算的，文字会按格子顶端空出整张表的高度。嵌进去后按上一块底边重算。
            cell.blocks._parse_block_vertical_spacing()
            consumed.update(id(block) for block in inners)

        if consumed:
            self.blocks.reset([block for block in self.blocks if id(block) not in consumed])
            # 内表移走后，后面的块还记着原来的段前距离，页尾会多出一串换行。
            self.blocks._parse_block_vertical_spacing()


    def _parse_table(self, **settings):
        '''Parse table layout:

        * detect explicit tables first based on shapes,
        * then stream tables based on original text blocks and parsed explicit tables;
        * move table contained blocks (text block or explicit table) to associated cell layout.
        '''
        # parse table structure/format recognized from explicit shapes
        if settings['parse_lattice_table']:
            self._table_parser.lattice_tables(
                settings['connected_border_tolerance'],
                settings['min_border_clearance'],
                settings['max_border_width'])

        # parse table structure based on implicit layout of text blocks
        if settings['parse_stream_table']:
            self._table_parser.stream_tables(
                settings['min_border_clearance'],
                settings['max_border_width'],
                settings['line_separate_threshold'])


    def _parse_paragraph(self, **settings):
        '''Create text block based on lines, and parse text format, e.g. text highlight,
        paragraph indentation '''
        # group lines to text block
        self.blocks.parse_block(
            settings['max_line_spacing_ratio'],
            settings['line_break_free_space_ratio'],
            settings['new_paragraph_free_space_ratio'],
            settings.get('paragraph_already', False),)

        # parse text format, e.g. highlight, underline
        self.blocks.parse_text_format(
            self.shapes.text_style_shapes,
            settings['delete_end_line_hyphen'])

        # paragraph / line spacing
        self.blocks.parse_spacing(
            settings['line_separate_threshold'],
            settings['line_break_width_ratio'],
            settings['line_break_free_space_ratio'],
            settings['lines_left_aligned_threshold'],
            settings['lines_right_aligned_threshold'],
            settings['lines_center_aligned_threshold'])
