-- Print the title once when the document's first heading already says it.
--
-- The title of a document often comes from its first heading. The templates print the
-- title above the body, so a screen reader would say it twice in a row. The heading
-- stays, because navigation by headings finds it, and so does the title in the file's
-- metadata: this filter only sets `title-in-body`, and templates/pdf_ua.tex and
-- templates/docx.openxml then leave out the title they would print.
--
-- When in doubt, the title is printed: twice is better than lost. So it is left out only if
--   * the heading is the first thing the body prints;
--   * nothing else is printed between the two (PRINTED_BEFORE_BODY);
--   * both are plain text. A formula, a note, a link, a subscript or any formatting has a
--     meaning that its text alone does not carry;
--   * the texts are equal, but for letter case and for the number and kind of spaces.
--     Accents written in another Unicode form count as a difference.

-- The metadata that a template prints between the title and the body.
local PRINTED_BEFORE_BODY = {
  "subtitle", "author", "date", "abstract", "include-before", "toc", "lof", "lot",
}
local PLAIN = { Str = true, Space = true, SoftBreak = true }
-- Lua's %s knows only ASCII. These print as a space too: no-break, the fixed widths of
-- U+2000 to U+200A, narrow no-break, mathematical and ideographic.
local SPACES = { "\u{00A0}", "\u{202F}", "\u{205F}", "\u{3000}" }
for code = 0x2000, 0x200A do
  table.insert(SPACES, utf8.char(code))
end

-- The text to compare, or nil when the content is not plain text or is empty.
local function plain_text(content)
  local kind = pandoc.utils.type(content)
  if kind == "Inlines" then
    for _, inline in ipairs(content) do
      if not PLAIN[inline.t] then
        return nil
      end
    end
    content = pandoc.utils.stringify(content)
  elseif kind ~= "string" then
    return nil
  end
  for _, space in ipairs(SPACES) do
    content = content:gsub(space, " ")
  end
  content = content:gsub("%s+", " "):match("^%s*(.-)%s*$")
  return content ~= "" and pandoc.text.lower(content) or nil
end

-- The first block that prints something: Docstruct puts an empty Div, an anchor, before
-- some headings.
local function first_printed(blocks)
  for _, block in ipairs(blocks) do
    if block.t == "Div" then
      local inner = first_printed(block.content)
      if inner then
        return inner
      end
    else
      return block
    end
  end
end

local function title_in_body(document)
  for _, name in ipairs(PRINTED_BEFORE_BODY) do
    if document.meta[name] then
      return false
    end
  end
  local first = first_printed(document.blocks)
  if not first or first.t ~= "Header" then
    return false
  end
  local title = plain_text(document.meta.title)
  return title ~= nil and title == plain_text(first.content)
end

function Pandoc(document)
  -- Only this filter decides, whatever the document's metadata says.
  document.meta["title-in-body"] = title_in_body(document) or nil
  return document
end
