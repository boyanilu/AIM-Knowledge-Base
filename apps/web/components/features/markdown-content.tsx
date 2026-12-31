"use client";

import * as React from "react";
import { useTranslations } from "next-intl";
import ReactMarkdown from "react-markdown";
import rehypeKatex from "rehype-katex";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";

import { Dialog, DialogContent, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { Spinner } from "@/components/ui/spinner";
import {
  AUTH_ASSET_IMAGE_RE, indexImageSources, resolveAssetImage, retainAssetImage, type ImageSource,
} from "@/lib/image-source";
import { splitMarkdownBlocks } from "@/lib/markdown-blocks";
import type { Citation } from "@/lib/types";
import { cn } from "@/lib/utils";

type MdNode = {
  type?: string;
  value?: string;
  url?: string;
  title?: string | null;
  alt?: string;
  children?: MdNode[];
  data?: Record<string, unknown> & { hProperties?: Record<string, unknown> };
  position?: {
    start: { offset?: number };
    end: { offset?: number };
  };
};

type HastNode = {
  type?: string;
  tagName?: string;
  value?: string;
  properties?: { className?: unknown; src?: string; href?: string };
  children?: HastNode[];
};

/** Normalize explicit LaTeX delimiters and fused display fences; never infer math from contents. */
function normalizeExplicitMathDelimiters(content: string): string {
  let normalized = "";
  let codeFence: string | null = null;
  let inlineCodeTicks = 0;
  let linkDestinationDepth = 0;
  let autolinkDestination = false;

  const hasOddBackslashRun = (index: number) => {
    let count = 0;
    for (let cursor = index; cursor >= 0 && content[cursor] === "\\"; cursor--) count++;
    return count % 2 === 1;
  };

  const isEscaped = (index: number) => {
    let count = 0;
    for (let cursor = index - 1; cursor >= 0 && content[cursor] === "\\"; cursor--) count++;
    return count % 2 === 1;
  };

  const findExplicitClose = (
    start: number,
    token: "\\)" | "\\]",
    inline: boolean,
  ) => {
    for (let cursor = start; cursor < content.length - 1; cursor++) {
      if (inline && content[cursor] === "\n") return -1;
      if (content[cursor] === "`") return -1;
      const lineStart = cursor === 0 || content[cursor - 1] === "\n";
      if (lineStart && /^ {0,3}(?:`{3,}|~{3,})/.test(content.slice(cursor))) return -1;
      if (content.startsWith(token, cursor) && hasOddBackslashRun(cursor)) return cursor;
    }
    return -1;
  };

  const findNextDollar = (start: number) => {
    for (let cursor = start; cursor < content.length; cursor++) {
      if (content[cursor] === "$" && !isEscaped(cursor)) return cursor;
    }
    return -1;
  };

  const startsLiteralDollarToken = (value: string) => {
    return /^(?:\s*\d|[A-Z][A-Z0-9_]*(?=$|[^A-Z0-9_]))/.test(value);
  };

  for (let index = 0; index < content.length;) {
    const lineStart = index === 0 || content[index - 1] === "\n";
    if (lineStart && inlineCodeTicks === 0) {
      const fenceMatch = /^( {0,3})(`{3,}|~{3,})/.exec(content.slice(index));
      if (fenceMatch) {
        const marker = fenceMatch[2];
        const newlineIndex = content.indexOf("\n", index);
        const lineEnd = newlineIndex === -1 ? content.length : newlineIndex + 1;
        const markerSuffix = content.slice(index + fenceMatch[0].length, lineEnd).trim();
        if (!codeFence) codeFence = marker;
        else if (
          codeFence[0] === marker[0]
          && marker.length >= codeFence.length
          && markerSuffix === ""
        ) codeFence = null;
        normalized += content.slice(index, lineEnd);
        index = lineEnd;
        continue;
      }

      if (!codeFence) {
        const fusedMathFence = /^( {0,3})\${4}[ \t]*(\r?\n|$)/.exec(content.slice(index));
        if (fusedMathFence) {
          const indent = fusedMathFence[1];
          const lineEnding = fusedMathFence[2] || "\n";
          normalized += `${indent}$$${lineEnding}${lineEnding}${indent}$$${fusedMathFence[2]}`;
          index += fusedMathFence[0].length;
          continue;
        }
      }

      if (!codeFence && /^ {0,3}\[[^\]\n]+\]:\s*/.test(content.slice(index))) {
        const newlineIndex = content.indexOf("\n", index);
        const lineEnd = newlineIndex === -1 ? content.length : newlineIndex + 1;
        normalized += content.slice(index, lineEnd);
        index = lineEnd;
        continue;
      }
    }

    if (!codeFence && content[index] === "`") {
      let runLength = 1;
      while (content[index + runLength] === "`") runLength++;
      if (inlineCodeTicks === 0) inlineCodeTicks = runLength;
      else if (inlineCodeTicks === runLength) inlineCodeTicks = 0;
      normalized += content.slice(index, index + runLength);
      index += runLength;
      continue;
    }

    if (!codeFence && inlineCodeTicks === 0) {
      if (autolinkDestination) {
        if (content[index] === ">" && !isEscaped(index)) autolinkDestination = false;
        normalized += content[index];
        index++;
        continue;
      }
      if (
        content[index] === "<"
        && /^(?:[A-Za-z][A-Za-z0-9+.-]{1,31}:|[^ <>@]+@)/.test(content.slice(index + 1))
      ) {
        autolinkDestination = true;
        normalized += content[index];
        index++;
        continue;
      }
      if (linkDestinationDepth > 0) {
        if (content[index] === "(" && !isEscaped(index)) linkDestinationDepth++;
        else if (content[index] === ")" && !isEscaped(index)) linkDestinationDepth--;
        normalized += content[index];
        index++;
        continue;
      }
      if (content[index] === "(" && content[index - 1] === "]" && !isEscaped(index)) {
        linkDestinationDepth = 1;
        normalized += content[index];
        index++;
        continue;
      }
      // MinerU 4.5 escapes the brackets in [IMG-n] as a Markdown link label.
      // Let Markdown unescape them instead of treating them as display math.
      if (content.startsWith("[\\[IMG-", index)) {
        const link = /^\[\\\[IMG-([1-9]\d*)\\\]\]\(#mineru-inline-p[1-9]\d*-img-\1\)/.exec(content.slice(index));
        if (link) {
          normalized += link[0];
          index += link[0].length;
          continue;
        }
      }
    }

    if (
      !codeFence
      && inlineCodeTicks === 0
      && content.startsWith("\\(", index)
      && hasOddBackslashRun(index)
    ) {
      const closingIndex = findExplicitClose(index + 2, "\\)", true);
      if (closingIndex !== -1) {
        normalized += `$${content.slice(index + 2, closingIndex)}$`;
        index = closingIndex + 2;
        continue;
      }
      normalized += "\\\\(";
      index += 2;
      continue;
    }

    if (
      !codeFence
      && inlineCodeTicks === 0
      && content.startsWith("\\[", index)
      && hasOddBackslashRun(index)
    ) {
      const closingIndex = findExplicitClose(index + 2, "\\]", false);
      if (closingIndex !== -1) {
        const math = content.slice(index + 2, closingIndex).replace(/^\s+|\s+$/g, "");
        normalized += `\n$$\n${math}\n$$\n`;
        index = closingIndex + 2;
        continue;
      }
      normalized += "\\\\[";
      index += 2;
      continue;
    }

    if (
      !codeFence
      && inlineCodeTicks === 0
      && content[index] === "$"
      && !isEscaped(index)
      && startsLiteralDollarToken(content.slice(index + 1))
    ) {
      const closingIndex = findNextDollar(index + 1);
      if (
        closingIndex === -1
        || startsLiteralDollarToken(content.slice(closingIndex + 1))
      ) {
        normalized += "\\$";
        index++;
        continue;
      }
    }

    if (
      !codeFence
      && inlineCodeTicks === 0
      && (content.startsWith("\\)", index) || content.startsWith("\\]", index))
      && hasOddBackslashRun(index)
    ) {
      normalized += `\\\\${content[index + 1]}`;
      index += 2;
      continue;
    }

    normalized += content[index];
    index++;
  }
  return normalized;
}

// Collect targets from the same parsed paragraphs that become visible captions.
// Code blocks, inline code and other raw HTML never enter the index.
function markMinerUImageAnchors(tree: MdNode) {
  const targets = new Set<string>();
  for (const node of tree.children ?? []) {
    if (node.type !== "paragraph" || node.children?.length !== 3) continue;
    const [open, close, label] = node.children;
    if (open.type !== "html" || close.type !== "html" || close.value !== "</a>" || label.type !== "text") continue;
    const match = /^<a id="(mineru-inline-p[1-9]\d*-img-([1-9]\d*))">$/.exec(open.value ?? "");
    if (!match || label.value?.trim() !== `[IMG-${match[2]}]`) continue;
    targets.add(`#${match[1]}`);
    node.data = {
      ...node.data,
      hProperties: { ...node.data?.hProperties, "data-mineru-image": match[1], tabIndex: -1 },
    };
    node.children = [{ type: "text", value: label.value.trim() }];
  }
  return targets;
}

const PCD_ROW_LIST = /\b(?:row_numbers|outside_range_rows)["']?\s*[=:：]\s*$/;

function remarkCitationLinks(citations: ReadonlyMap<string, Citation>) {
  return () => {
    const visit = (node: MdNode, targets: ReadonlySet<string>) => {
      if (node.type === "link") {
        if (node.url && targets.has(node.url)) {
          node.data = {
            ...node.data,
            hProperties: { ...node.data?.hProperties, "data-mineru-local": "true" },
          };
        }
        return;
      }
      if (node.type === "code" || node.type === "inlineCode") return;
      if (!node.children) return;
      node.children = node.children.flatMap((child) => {
        if (child.type !== "text" || typeof child.value !== "string") {
          visit(child, targets);
          return [child];
        }

        const parts: MdNode[] = [];
        // Raw TeX and unclosed streaming math are still text nodes. Consume
        // root indices and escaped brackets without capturing them as citations.
        const re = /\\(?:sqrt[ \t]*)?\[\d+\]|\[(\d+)\]/g;
        let last = 0;
        let match: RegExpExecArray | null;
        while ((match = re.exec(child.value))) {
          // A bracketed number is only interactive when the backend supplied
          // traceable metadata for that exact number. Never manufacture a
          // disabled "citation" control for model-invented references.
          if (!match[1]) continue;
          const citation = citations.get(match[1]);
          if (!citation) continue;
          // Streamed row lists arrive before the server marks them as inline code.
          if (citation.pcd && PCD_ROW_LIST.test(child.value.slice(last, match.index))) continue;
          if (match.index > last) {
            parts.push({ type: "text", value: child.value.slice(last, match.index) });
          }
          parts.push({
            type: "link",
            // Hash URLs survive react-markdown's URL sanitizer; the renderer below
            // replaces them with buttons, so citation clicks never navigate.
            url: `#citation-${match[1]}`,
            title: null,
            children: [{ type: "text", value: match[1] }],
            data: { hProperties: { "data-citation": match[1] } },
          });
          last = match.index + match[0].length;
        }
        if (!parts.length) return [child];
        if (last < child.value.length) {
          parts.push({ type: "text", value: child.value.slice(last) });
        }
        return parts;
      });
    };
    return (tree: MdNode) => visit(tree, markMinerUImageAnchors(tree));
  };
}

function parseIncompleteStreamingImage(content: string, start: number): { alt: string } | null {
  let index = start + 2;
  let bracketDepth = 1;
  while (index < content.length) {
    const character = content[index];
    if (character === "\\") {
      index += 2;
      continue;
    }
    if (character === "\n" || character === "\r") return null;
    if (character === "[") bracketDepth++;
    if (character === "]") {
      bracketDepth--;
      if (bracketDepth === 0) break;
    }
    index++;
  }
  if (index >= content.length) return { alt: content.slice(start + 2) };

  const alt = content.slice(start + 2, index);
  index++;
  if (index >= content.length) return { alt };
  if (content[index] !== "(") return null;
  index++;

  let parenthesisDepth = 0;
  let angleDestination = false;
  while (index < content.length) {
    const character = content[index];
    if (character === "\\") {
      index += 2;
      continue;
    }
    if (character === "\n" || character === "\r") return null;
    if (character === "<" && !angleDestination) angleDestination = true;
    else if (character === ">" && angleDestination) angleDestination = false;
    else if (!angleDestination && character === "(") parenthesisDepth++;
    else if (!angleDestination && character === ")") {
      if (parenthesisDepth === 0) return null;
      parenthesisDepth--;
    }
    index++;
  }
  return { alt };
}

function findIncompleteStreamingImage(content: string): { start: number; alt: string } | null {
  let codeFence: string | null = null;
  let inlineCodeTicks = 0;
  for (let index = 0; index < content.length;) {
    const lineStart = index === 0 || content[index - 1] === "\n";
    if (lineStart && inlineCodeTicks === 0) {
      const fenceMatch = /^( {0,3})(`{3,}|~{3,})/.exec(content.slice(index));
      if (fenceMatch) {
        const marker = fenceMatch[2];
        const newlineIndex = content.indexOf("\n", index);
        const lineEnd = newlineIndex === -1 ? content.length : newlineIndex + 1;
        const markerSuffix = content.slice(index + fenceMatch[0].length, lineEnd).trim();
        if (!codeFence) codeFence = marker;
        else if (
          codeFence[0] === marker[0]
          && marker.length >= codeFence.length
          && markerSuffix === ""
        ) codeFence = null;
        index = lineEnd;
        continue;
      }
    }
    if (codeFence) {
      index++;
      continue;
    }
    if (content[index] === "`") {
      let runLength = 1;
      while (content[index + runLength] === "`") runLength++;
      if (inlineCodeTicks === 0) inlineCodeTicks = runLength;
      else if (inlineCodeTicks === runLength) inlineCodeTicks = 0;
      index += runLength;
      continue;
    }
    if (inlineCodeTicks > 0) {
      index++;
      continue;
    }
    if (content[index] === "\\") {
      index += 2;
      continue;
    }
    if (content[index] === "!" && content[index + 1] === "[") {
      const candidate = parseIncompleteStreamingImage(content, index);
      if (candidate) return { start: index, alt: candidate.alt };
    }
    index++;
  }
  return null;
}

function remarkStreamingImagePlaceholder(content: string) {
  const incomplete = findIncompleteStreamingImage(content);
  return () => (tree: MdNode) => {
    if (!incomplete) return;
    const placeholder: MdNode = {
      type: "image",
      url: "",
      title: null,
      alt: incomplete.alt,
      data: { hProperties: { "data-streaming-image": "true" } },
    };
    const replaceFromOffset = (node: MdNode): boolean => {
      const children = node.children;
      if (!children) return false;
      for (let index = 0; index < children.length; index++) {
        const child = children[index];
        const childStart = child.position?.start.offset;
        const childEnd = child.position?.end.offset;
        if (childStart === undefined || childEnd === undefined) continue;
        if (incomplete.start < childStart) return false;
        if (incomplete.start === childStart) {
          children.splice(index, children.length - index, placeholder);
          return true;
        }
        if (incomplete.start >= childEnd) continue;
        if (child.type === "text" && typeof child.value === "string") {
          const replacement: MdNode[] = [];
          const prefix = content.slice(childStart, incomplete.start);
          if (prefix) replacement.push({ ...child, value: prefix });
          replacement.push(placeholder);
          children.splice(index, children.length - index, ...replacement);
          return true;
        }
        return replaceFromOffset(child);
      }
      return false;
    };
    replaceFromOffset(tree);
  };
}

/**
 * 知识库与模型输出常把百分号写成 `5.2%`，而 TeX 会把裸 `%` 当作注释起点。
 * 在 rehype-katex 消费数学 HAST 前补全转义，避免改写普通 Markdown、URL 或代码块。
 */
function rehypeMathLiteralPercent() {
  return (tree: HastNode) => {
    const escapeLiteralPercents = (value: string) => {
      let escaped = "";
      for (let index = 0; index < value.length; index++) {
        const character = value[index];
        if (character !== "%") {
          escaped += character;
          continue;
        }

        let precedingBackslashes = 0;
        for (let cursor = index - 1; cursor >= 0 && value[cursor] === "\\"; cursor--) {
          precedingBackslashes++;
        }
        escaped += precedingBackslashes % 2 === 0 ? "\\%" : "%";
      }
      return escaped;
    };

    const escapeText = (node: HastNode) => {
      if (node.type === "text" && typeof node.value === "string") {
        node.value = escapeLiteralPercents(node.value);
      }
      node.children?.forEach(escapeText);
    };
    const visit = (node: HastNode) => {
      const rawClassName = node.properties?.className;
      const classNames = Array.isArray(rawClassName)
        ? rawClassName.filter((value): value is string => typeof value === "string")
        : typeof rawClassName === "string"
          ? rawClassName.split(/\s+/)
          : [];
      if (classNames.some((name) => name === "math-inline" || name === "math-display")) {
        node.children?.forEach(escapeText);
        return;
      }
      node.children?.forEach(visit);
    };
    visit(tree);
  };
}


/** Prefer an explicit #source link, otherwise place one action after the first embed. */
function rehypeImageSources(sources: ReadonlyMap<string, ImageSource | null>) {
  return () => {
    const linked = new Set<string>();
    function collectLinks(node: HastNode) {
      const href = node.properties?.href;
      if (node.tagName === "a" && href?.endsWith("#source")) {
        const url = href.slice(0, -"#source".length);
        if (sources.get(url)) {
          if (node.children?.some((child) => child.tagName === "img" && child.properties?.src === url)) {
            // Preserve the nested picture and its preview, then add the action outside.
            node.properties = { ...node.properties, href: url };
          } else if (linked.has(url)) {
            node.tagName = "span";
            node.properties = {};
          } else {
            linked.add(url);
          }
        }
      }
      node.children?.forEach(collectLinks);
    }
    function visit(node: HastNode, enclosingLink?: Set<string>) {
      if (!node.children?.length) return;
      node.children = node.children.flatMap((child) => {
        const urls = enclosingLink ?? new Set<string>();
        const src = child.tagName === "img" && child.properties?.src;
        if (src && sources.get(src) && !linked.has(src)) {
          urls.add(src);
          linked.add(src);
        }
        visit(child, child.tagName === "a" ? urls : enclosingLink);
        if (enclosingLink || !urls.size) return [child];
        const links = Array.from(urls, (url) => ({
          type: "element", tagName: "a", properties: { href: url + "#source" }, children: [],
        }));
        return [child, ...links];
      });
    }
    return (tree: HastNode) => {
      collectLinks(tree);
      visit(tree);
    };
  };
}

const MarkdownLinkContext = React.createContext<{
  sourceIds: readonly string[];
  citationByNumber: ReadonlyMap<string, Citation>;
  imageSources: ReadonlyMap<string, ImageSource | null>;
  highlightImageUrl?: string;
  streaming?: boolean;
  onCitationClick?: (citation: Citation, imageUrl?: string) => void;
}>({ sourceIds: [], citationByNumber: new Map(), imageSources: new Map() });


function ImageLoadingPlaceholder({ authCandidate }: { authCandidate?: string }) {
  const t = useTranslations("Markdown");
  return (
    <span
      data-auth-asset-loading={authCandidate}
      data-image-loading="true"
      className="my-2 flex h-40 w-64 max-w-full items-center justify-center rounded-md border bg-muted/60"
    >
      <Spinner
        aria-label={t("imageLoading")}
        className="size-6 text-muted-foreground motion-reduce:[animation-duration:6s]"
      />
    </span>
  );
}

function MdImage(props: React.ImgHTMLAttributes<HTMLImageElement> & {
  "data-streaming-image"?: string | boolean;
}) {
  const t = useTranslations("Markdown");
  const { sourceIds, highlightImageUrl, streaming } = React.useContext(MarkdownLinkContext);
  const [broken, setBroken] = React.useState(false);
  const src = typeof props.src === "string" ? props.src : "";
  const highlighted = src === highlightImageUrl;
  const candidate = resolveAssetImage(src, sourceIds);
  const external = /^(https?:|data:|blob:)/.test(src);
  const [loaded, setLoaded] = React.useState<{ candidate: string; url: string } | null>(null);
  const blobSrc = loaded && loaded.candidate === candidate ? loaded.url : null;

  React.useEffect(() => {
    setBroken(false);
    setLoaded(null);
    if (!candidate) return;
    let alive = true;
    const current = retainAssetImage(candidate);
    void current.url.then((url) => {
      if (!alive) return;
      if (url) setLoaded({ candidate, url });
      else setBroken(true);
    });
    return () => {
      alive = false;
      current.release();
    };
  }, [candidate, src]);

  if (props["data-streaming-image"] === "true" || props["data-streaming-image"] === true
      || (streaming && src.startsWith("#fig-"))) {
    return <ImageLoadingPlaceholder />;
  }
  if (broken || (!external && !candidate)) {
    return (
      <span className="my-1 inline-flex max-w-full items-center gap-1.5 rounded-md border border-dashed bg-muted/40 px-2 py-1 text-xs text-muted-foreground">
        {t("imageUnavailable", { alt: props.alt ?? "" })}
      </span>
    );
  }
  if (candidate && !blobSrc) {
    return <ImageLoadingPlaceholder authCandidate={candidate} />;
  }
  return (
    // eslint-disable-next-line @next/next/no-img-element
    <img
      {...props}
      src={blobSrc ?? src}
      alt={props.alt ?? t("image")}
      data-image-target={highlighted || undefined}
      onLoad={highlighted ? (event) => event.currentTarget.scrollIntoView({ block: "center" }) : undefined}
      onError={() => setBroken(true)}
      className={cn("my-2 max-h-80 max-w-full rounded-md border", highlighted && "ring-2 ring-primary ring-offset-2", props.className)}
    />
  );
}

const MinerUDocumentTargets = React.createContext<ReadonlySet<string> | null>(null);

function MdLink({
  href, children, "data-mineru-local": localTarget, ...props
}: React.AnchorHTMLAttributes<HTMLAnchorElement> & { "data-mineru-local"?: string }) {
  const t = useTranslations("Markdown");
  const documentTargets = React.useContext(MinerUDocumentTargets);
  const { sourceIds, citationByNumber, imageSources, onCitationClick, streaming } = React.useContext(MarkdownLinkContext);
  const inlineImage = href?.match(/^#(mineru-inline-p[1-9]\d*-img-([1-9]\d*))$/);
  if (inlineImage && children === `[IMG-${inlineImage[2]}]`) {
    if (!localTarget && !documentTargets?.has(inlineImage[1])) return <>{children}</>;
    return (
      <button
        type="button"
        className="text-primary underline underline-offset-2"
        onClick={(event) => {
          const owner = event.currentTarget.closest("[data-markdown-document]") ?? event.currentTarget.closest(".answer-prose");
          const caption = owner?.querySelector<HTMLElement>(`[data-mineru-image="${inlineImage[1]}"]`);
          caption?.focus({ preventScroll: true });
          caption?.scrollIntoView({ block: "center" });
        }}
      >
        {children}
      </button>
    );
  }
  if (streaming && href?.startsWith("#fig-")) return <span>{children}</span>;
  if (href?.endsWith("#source") && AUTH_ASSET_IMAGE_RE.test(href)) {
    const url = href.slice(0, -"#source".length);
    const source = imageSources.get(url);
    if (!source) return <span className="text-xs text-muted-foreground">{t("imageSourceUnavailable")}</span>;
    const { citation, refs } = source;
    return (
      <span className={cn("flex-wrap gap-1", children ? "inline-flex" : "mb-2 flex")}>
        {refs.map((ref) => (
          <button
            key={ref.input_index ?? 0}
            type="button"
            disabled={!onCitationClick}
            onClick={() => onCitationClick?.(citation, url)}
            className="inline-flex items-center gap-1 rounded-md bg-primary/5 px-2 py-1 text-xs text-primary hover:bg-primary/10 focus-visible:ring-2 focus-visible:ring-ring"
          >
            {ref.input_index && <span>{t("inputNumber", { index: ref.input_index })}</span>}
            {t(ref.match_kind === "exact" || ref.match_kind === "near_duplicate" ? "imageSource"
              : ref.match_kind === "partial_match" ? "partialSource" : "candidateSource", { number: citation.n })}
          </button>
        ))}
      </span>
    );
  }
  const citationMatch = href?.match(/^#citation-(\d+)$/);
  if (citationMatch) {
    const n = citationMatch[1];
    const citation = citationByNumber.get(n);
    return (
      <button
        type="button"
        disabled={!citation}
        onClick={(event) => {
          event.preventDefault();
          event.stopPropagation();
          if (citation) onCitationClick?.(citation);
        }}
        className={cn(
          "relative -top-px mx-0.5 inline-flex items-center justify-center font-semibold leading-none no-underline outline-none transition-colors align-baseline focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1",
          citation?.pcd
            ? "h-6 cursor-pointer whitespace-nowrap rounded-md bg-blue-50 px-1.5 text-xs text-blue-700 hover:bg-blue-100 hover:underline dark:bg-blue-400/15 dark:text-blue-200 dark:hover:bg-blue-400/25"
            : "size-[18px] rounded-full bg-muted font-mono text-[10px] text-muted-foreground",
          !citation && "cursor-default opacity-60",
          citation && !citation.pcd && "cursor-pointer hover:bg-muted-foreground/20 hover:text-foreground",
        )}
        aria-label={citation?.pcd ? `${t("pcdSource", { number: n })} · ${citation.heading}`
          : citation ? t("openSource", { number: n }) : t("source", { number: n })}
        title={citation?.heading || t("source", { number: n })}
      >
        {citation?.pcd ? t("pcdSource", { number: n }) : children}
      </button>
    );
  }
  if (href && resolveAssetImage(href, sourceIds)) {
    return (
      <Dialog>
        <DialogTrigger asChild>
          <button type="button" title={props.title} className="cursor-pointer text-start underline underline-offset-2">
            {children}
          </button>
        </DialogTrigger>
        <DialogContent aria-describedby={undefined} className="w-[95vw] max-w-5xl">
          <DialogTitle>{props.title || t("image")}</DialogTitle>
          <MdImage src={href} alt={props.title || t("image")} className="mx-auto max-h-[75vh] object-contain" />
        </DialogContent>
      </Dialog>
    );
  }
  return <a href={href} target="_blank" rel="noopener noreferrer" {...props}>{children}</a>;
}

export const MarkdownContent = React.memo(function MarkdownContent({
  content,
  citations,
  onCitationClick,
  highlightImageUrl,
  streaming = false,
}: {
  content: string;
  citations?: Citation[];
  onCitationClick?: (citation: Citation, imageUrl?: string) => void;
  highlightImageUrl?: string;
  streaming?: boolean;
}) {
  const citationByNumber = React.useMemo(() => {
    return new Map(
      (citations ?? [])
        .filter(
          (citation) => citation.kind !== "external"
            && Number.isInteger(citation.n)
            && citation.n > 0
            && Boolean(citation.source_id && (citation.chunk_id || citation.pcd)),
        )
        .map((citation) => [String(citation.n), citation]),
    );
  }, [citations]);
  const citationPlugin = React.useMemo(
    () => remarkCitationLinks(citationByNumber),
    [citationByNumber],
  );
  const imageSources = React.useMemo(() => indexImageSources(citationByNumber.values()), [citationByNumber]);

  const citationSourceIds = React.useMemo(() => {
    const ids: string[] = [];
    const seen = new Set<string>();
    for (const citation of citations ?? []) {
      const id = citation.source_id?.trim();
      if (id && !seen.has(id)) {
        seen.add(id);
        ids.push(id);
      }
    }
    return ids;
  }, [citations]);

  const linkContext = React.useMemo(
    () => ({ sourceIds: imageSources.size ? [] : citationSourceIds, citationByNumber, imageSources, highlightImageUrl, onCitationClick, streaming }),
    [citationSourceIds, citationByNumber, imageSources, highlightImageUrl, onCitationClick, streaming],
  );
  const normalizedContent = normalizeExplicitMathDelimiters(content);
  return (
    <MarkdownLinkContext.Provider value={linkContext}>
      <div
        className={cn("answer-prose text-foreground", streaming && "answer-prose--streaming")}
        aria-busy={streaming || undefined}
      >
      <ReactMarkdown
        remarkPlugins={[
          remarkGfm,
          remarkMath,
          ...(streaming ? [remarkStreamingImagePlaceholder(normalizedContent)] : []),
          citationPlugin,
        ]}
        rehypePlugins={[
          ...(imageSources.size ? [rehypeImageSources(imageSources)] : []),
          rehypeMathLiteralPercent,
          [
            rehypeKatex,
            {
              trust: false,
              throwOnError: false,
              strict: "warn",
              maxSize: 100,
              maxExpand: 1000,
            },
          ],
        ]}
        components={{ img: MdImage, a: MdLink }}
      >
        {normalizedContent}
      </ReactMarkdown>
      </div>
    </MarkdownLinkContext.Provider>
  );
});

// Each block parses independently. Share its rendered captions with links
// in the other blocks of this document without parsing the entire text again.
function MinerUDocument({ children }: { children: React.ReactNode }) {
  const root = React.useRef<HTMLDivElement>(null);
  const [targets, setTargets] = React.useState<ReadonlySet<string> | null>(null);
  React.useLayoutEffect(() => {
    const captions = root.current?.querySelectorAll<HTMLElement>("[data-mineru-image]");
    if (captions) setTargets(new Set(Array.from(captions, (node) => node.dataset.mineruImage!)));
  }, [children]);
  return (
    <div className="contents" data-markdown-document="" ref={root}>
      <MinerUDocumentTargets.Provider value={targets}>{children}</MinerUDocumentTargets.Provider>
    </div>
  );
}

/**
 * 大文档分块渲染：把整份内容切成若干块，每块独立 `MarkdownContent`，块容器加
 * `content-visibility:auto`（见 globals.css `.md-block`），让浏览器跳过屏幕外块的
 * 布局/绘制。解析与 DOM 都摊成块，避免一次性渲染超大文档导致的卡顿/冻结。
 *
 * 仅用于「解析内容」这类无引用（citations）的长文本；答案流仍走 `MarkdownContent`。
 * 内容较短时（单块）直接渲染，不引入额外包裹。
 */
export const ChunkedMarkdown = React.memo(function ChunkedMarkdown({
  content,
  highlightImageUrl,
}: {
  content: string;
  highlightImageUrl?: string;
}) {
  const blocks = React.useMemo(() => splitMarkdownBlocks(content), [content]);
  if (blocks.length <= 1) {
    return <MarkdownContent content={content} highlightImageUrl={highlightImageUrl} />;
  }
  const rendered = blocks.map((block, index) => (
    // 索引作 key 安全：blocks 由 content 纯函数派生，同一 content 顺序稳定。
    <div key={index} className="md-block">
      <MarkdownContent content={block} highlightImageUrl={highlightImageUrl} />
    </div>
  ));
  // Page and image numbers start over in each document, even in the same viewer.
  return content.includes("mineru-inline-p")
    ? <MinerUDocument>{rendered}</MinerUDocument>
    : <>{rendered}</>;
});

/**
 * 大文档原始文本分块渲染：与 `ChunkedMarkdown` 同一套切块 + `.md-block` 策略，
 * 但不走 Markdown 解析，块内为纯文本 `<pre>`。用于详情面板「原始 Markdown」
 * 模式，避免单块超长 `pre-wrap` 在面板拖宽时全量换行重排。
 *
 * 短文本（单块）直接渲染，不引入额外包裹；答案流 / 预览模式不受影响。
 */
export const ChunkedRawText = React.memo(function ChunkedRawText({
  content,
}: {
  content: string;
}) {
  const blocks = React.useMemo(() => splitMarkdownBlocks(content), [content]);
  // 与改前 TextBody raw 的 `<pre>` 字号/换行一致；m-0 避免多块相邻时浏览器默认 pre 外边距叠出缝隙。
  const textClassName =
    "m-0 whitespace-pre-wrap break-words font-mono text-xs leading-relaxed";

  if (blocks.length <= 1) {
    return <pre className={textClassName}>{content}</pre>;
  }
  return (
    <>
      {blocks.map((block, index) => (
        // 索引作 key 安全：blocks 由 content 纯函数派生，同一 content 顺序稳定。
        <div key={index} className="md-block">
          <pre className={textClassName}>{block}</pre>
        </div>
      ))}
    </>
  );
});
