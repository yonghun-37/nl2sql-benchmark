import {element} from "./ui.js";

export function promptLabel(prompt) {
  if (!prompt?.name) return "";
  return prompt.resolved_version == null ? prompt.name : `${prompt.name} v${prompt.resolved_version}`;
}

export function leakageBadge() {
  return element("span", "prompt-badge", "유출 의심");
}

// Hirschberg's LCS keeps memory proportional to the number of lines.
function lcsLengths(left, right, reverse) {
  const lengths = new Uint32Array(right.length + 1);
  for (let i = 0; i < left.length; i++) {
    const line = left[reverse ? left.length - 1 - i : i];
    let diagonal = 0;
    for (let j = 0; j < right.length; j++) {
      const before = lengths[j + 1];
      lengths[j + 1] = line === right[reverse ? right.length - 1 - j : j]
        ? diagonal + 1 : Math.max(before, lengths[j]);
      diagonal = before;
    }
  }
  return lengths;
}

function matchingLines(left, right, leftOffset = 0, rightOffset = 0) {
  if (!left.length || !right.length) return [];
  if (left.length === 1) {
    const index = right.indexOf(left[0]);
    return index < 0 ? [] : [[leftOffset, rightOffset + index]];
  }
  const middle = Math.floor(left.length / 2);
  const forward = lcsLengths(left.slice(0, middle), right, false);
  const backward = lcsLengths(left.slice(middle), right, true);
  let best = -1;
  let split = 0;
  for (let index = 0; index <= right.length; index++) {
    const score = forward[index] + backward[right.length - index];
    if (score > best) {
      best = score;
      split = index;
    }
  }
  if (best === 0) return [];
  return [
    ...matchingLines(left.slice(0, middle), right.slice(0, split), leftOffset, rightOffset),
    ...matchingLines(left.slice(middle), right.slice(split), leftOffset + middle, rightOffset + split),
  ];
}

export function renderPromptDiff(target, before, after, beforeLabel, afterLabel) {
  const left = before.split(/\r\n|\n|\r/);
  const right = after.split(/\r\n|\n|\r/);
  let prefix = 0;
  while (prefix < Math.min(left.length, right.length) && left[prefix] === right[prefix]) prefix++;
  let endLeft = left.length;
  let endRight = right.length;
  while (endLeft > prefix && endRight > prefix && left[endLeft - 1] === right[endRight - 1]) {
    endLeft--;
    endRight--;
  }
  const lines = element("pre", "prompt-diff");
  lines.tabIndex = 0;
  lines.setAttribute("aria-label", "프롬프트 줄 비교");
  const add = (symbol, line, className) => lines.append(element("span", className, `${symbol} ${line}`));
  let l = 0;
  let r = 0;
  for (; l < prefix; l++, r++) add(" ", left[l], "");
  for (const [i, j] of [...matchingLines(left.slice(prefix, endLeft), right.slice(prefix, endRight), prefix, prefix),
    [endLeft, endRight]]) {
    for (; l < i; l++) add("−", left[l], "prompt-removed");
    for (; r < j; r++) add("+", right[r], "prompt-added");
    if (i < endLeft) {
      add(" ", left[l], "");
      l++;
      r++;
    }
  }
  for (; l < left.length; l++) add(" ", left[l], "");
  const legend = element("p", "prompt-diff-legend");
  legend.append(element("span", "prompt-removed", `− ${beforeLabel}`),
    element("span", "prompt-added", `+ ${afterLabel}`));
  target.replaceChildren(legend, lines);
  target.hidden = false;
}
