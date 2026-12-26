-- Print the title once when the document's first heading already says it.
--
-- The title of a document often comes from its first heading. The templates print the
-- title above the body, so a screen reader would say it twice in a row. The heading
-- stays, because navigation by headings finds it, and so does the title in the file's
-- metadata: this filter only sets `title-in-body`, and templates/pdf_ua.tex and
-- templates/docx.openxml then leave out the title they would print.
--
-- Only the first thing printed counts: a heading after other text does not follow the
-- title. Letter case and spaces do not tell two titles apart. A title with an author or a
-- date is printed, because they go with it.

local function text(content)
  return pandoc.text.lower(pandoc.utils.stringify(content)):gsub("%s+", " "):match("^%s*(.-)%s*$")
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

function Pandoc(document)
  local meta = document.meta
  local first = first_printed(document.blocks)
  -- Only this filter decides, whatever the document's metadata says.
  meta["title-in-body"] = nil
  if meta.title and not meta.author and not meta.date and first and first.t == "Header" then
    local title = text(meta.title)
    if title ~= "" and title == text(first.content) then
      meta["title-in-body"] = true
    end
  end
  return document
end
