/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import { Extension } from "@tiptap/core";
import type { Node } from "@tiptap/pm/model";
import { Plugin, PluginKey } from "@tiptap/pm/state";
import { Decoration, DecorationSet } from "@tiptap/pm/view";
import { CORE_EXTENSIONS } from "../constants/extension";

const directionPluginKey = new PluginKey<DecorationSet>("workItemTextDirection");

function isListItem(type: string | undefined): boolean {
  return type === CORE_EXTENSIONS.LIST_ITEM || type === CORE_EXTENSIONS.TASK_ITEM;
}

export function getTextDirectionDecorations(doc: Node): DecorationSet {
  const decorations: Decoration[] = [];

  doc.descendants((node, pos, parent, index) => {
    const type = node.type.name;

    if (type === CORE_EXTENSIONS.CODE_BLOCK) {
      decorations.push(Decoration.node(pos, pos + node.nodeSize, { dir: "ltr" }));
      return false;
    }

    // The first paragraph supplies the list item's direction so its marker follows its text.
    // HTML's dir="auto" skips descendant elements that declare their own direction.
    const isFirstListParagraph = type === CORE_EXTENSIONS.PARAGRAPH && index === 0 && isListItem(parent?.type.name);
    if (
      !isFirstListParagraph &&
      (type === CORE_EXTENSIONS.PARAGRAPH || type === CORE_EXTENSIONS.HEADING || isListItem(type))
    ) {
      decorations.push(Decoration.node(pos, pos + node.nodeSize, { dir: "auto" }));
    }
  });

  return DecorationSet.create(doc, decorations);
}

export const WorkItemTextDirection = Extension.create({
  name: "workItemTextDirection",
  addProseMirrorPlugins() {
    return [
      new Plugin<DecorationSet>({
        key: directionPluginKey,
        state: {
          init: (_, state) => getTextDirectionDecorations(state.doc),
          apply: (transaction, decorations) =>
            transaction.docChanged ? getTextDirectionDecorations(transaction.doc) : decorations,
        },
        props: {
          decorations: (state) => directionPluginKey.getState(state),
        },
      }),
    ];
  },
});
