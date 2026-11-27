/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import { Schema } from "@tiptap/pm/model";
import type { Node } from "@tiptap/pm/model";
import { Decoration } from "@tiptap/pm/view";
import { describe, expect, it } from "vitest";
import { getTextDirectionDecorations } from "../src/core/extensions/work-item-text-direction";

const schema = new Schema({
  nodes: {
    doc: { content: "block+" },
    paragraph: {
      group: "block",
      content: "text*",
      attrs: { textAlign: { default: null } },
    },
    heading: { group: "block", content: "text*" },
    bulletList: { group: "block", content: "listItem+" },
    listItem: { content: "paragraph block*" },
    taskList: { group: "block", content: "taskItem+" },
    taskItem: { content: "paragraph block*" },
    codeBlock: { group: "block", content: "text*", code: true },
    text: {},
  },
});

function paragraph(text: string, textAlign: string | null = null): Node {
  return schema.node("paragraph", { textAlign }, schema.text(text));
}

describe("work item text direction", () => {
  it("adds view-only direction to paragraphs and headings while preserving manual alignment", () => {
    const doc = schema.node("doc", null, [
      paragraph("۱۴۰۵. توضیحات", "center"),
      schema.node("heading", null, schema.text("English heading")),
      paragraph("فارسی با Plane و 42"),
    ]);
    const savedContent = doc.toJSON();
    const expected: Decoration[] = [];
    doc.forEach((node, offset) => {
      expected.push(Decoration.node(offset, offset + node.nodeSize, { dir: "auto" }));
    });

    expect(getTextDirectionDecorations(doc).find()).toEqual(expected);
    expect(doc.toJSON()).toEqual(savedContent);
    expect(getTextDirectionDecorations(schema.nodeFromJSON(savedContent)).find()).toEqual(expected);
  });

  it("lets list markers follow the first paragraph and gives nested items their own direction", () => {
    const innerItem = schema.node("taskItem", null, [paragraph("English")]);
    const innerList = schema.node("taskList", null, [innerItem]);
    const secondParagraph = paragraph("Second paragraph");
    const outerItem = schema.node("listItem", null, [paragraph("فارسی"), secondParagraph, innerList]);
    const doc = schema.node("doc", null, [schema.node("bulletList", null, [outerItem])]);
    const expected: Decoration[] = [];

    doc.descendants((node, pos) => {
      if (node === outerItem || node === secondParagraph || node === innerItem) {
        expected.push(Decoration.node(pos, pos + node.nodeSize, { dir: "auto" }));
      }
    });

    expect(getTextDirectionDecorations(doc).find()).toEqual(expected);
  });

  it("keeps code blocks left-to-right, including inside a list", () => {
    const firstParagraph = paragraph("توضیح");
    const code = schema.node("codeBlock", null, schema.text("نام = 42"));
    const item = schema.node("listItem", null, [firstParagraph, code]);
    const doc = schema.node("doc", null, [schema.node("bulletList", null, [item])]);
    const codeStart = firstParagraph.nodeSize + 2;

    expect(getTextDirectionDecorations(doc).find(codeStart + 1, codeStart + code.nodeSize - 1)).toContainEqual(
      Decoration.node(codeStart, codeStart + code.nodeSize, { dir: "ltr" })
    );
  });
});
