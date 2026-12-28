-- Alternate text for formulas in the PDF/UA output.
--
-- A caller marks a formula with its spoken form:
--
--   Span ("", ["accessilia-formula"], [("alt", "<text>")]) [Math ...]
--
-- and this filter turns the span into a TeX group that sets the alternate
-- text of the formula it holds (\AccessiliaFormulaAlt, defined in
-- pdf_ua.tex), so the Formula structure element gets /Alt <text> instead of
-- latex-lab's default "LaTeX formula starts ... ends". The group also turns
-- math collection back on (\AccessiliaFormulaCollect, also in pdf_ua.tex):
-- table alignment can switch it off while it builds a cell, and a formula set
-- uncollected gets no Formula element at all.
--
-- The sidecar rejects raw TeX in the incoming AST; this filter is the only
-- source of raw TeX, and it drops every character that is special to TeX
-- from the text, so the alternate text cannot inject commands or unbalance
-- the group. A span with an empty alt keeps the Formula element with
-- latex-lab's default /Alt; a span without the class renders its content
-- unchanged.
--
-- Every formula is also preceded by a marker that writes its 0-based position
-- in the AST to the LaTeX log (\AccessiliaFormulaMarker in pdf_ua.tex). When
-- the engine refuses a formula, the last marker before the error names it, so
-- the recovery can show that formula as text without halving the document.

local FORMULA_CLASS = "accessilia-formula"
local TEX_SPECIALS = "[\\{}$&#^_%%~]"
local formula_index = 0

local function safe_text(text)
  text = text:gsub(TEX_SPECIALS, " "):gsub("%s+", " ")
  return text:match("^%s*(.-)%s*$")
end

function Math(math)
  local marker = pandoc.RawInline(
    "latex", "\\AccessiliaFormulaMarker{" .. formula_index .. "}"
  )
  formula_index = formula_index + 1
  return { marker, math }
end

function Span(span)
  if not span.classes:includes(FORMULA_CLASS) then
    return nil
  end
  local alt = safe_text(span.attributes["alt"] or "")
  local open = "{\\AccessiliaFormulaCollect"
  if alt ~= "" then
    open = open .. "\\AccessiliaFormulaAlt{" .. alt .. "}"
  end
  local inlines = { pandoc.RawInline("latex", open) }
  for _, inline in ipairs(span.content) do
    table.insert(inlines, inline)
  end
  table.insert(inlines, pandoc.RawInline("latex", "}"))
  return inlines
end
