"use client";

import * as React from "react";
import { useTranslations } from "next-intl";
import ReactMarkdown from "react-markdown";
import rehypeKatex from "rehype-katex";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";

import { Dialog, DialogContent, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { Spinner } from "@/components/ui/spinner";
import { API_BASE } from "@/lib/api";
import { getToken } from "@/lib/auth";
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
  data?: Record<string, unknown>;
  position?: {
    start: { offset?: number };
    end: { offset?: number };
  };
};

type HastNode = {
  type?: string;
  value?: string;
  properties?: { className?: unknown };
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

function remarkCitationLinks(validNumbers: ReadonlySet<string>) {
  return () => {
    const visit = (node: MdNode) => {
      if (node.type === "link" || node.type === "code" || node.type === "inlineCode") return;
      if (!node.children) return;
      node.children = node.children.flatMap((child) => {
        if (child.type !== "text" || typeof child.value !== "string") {
          visit(child);
          return [child];
        }

        const parts: MdNode[] = [];
        const re = /\[(\d+)\]/g;
        let last = 0;
        let match: RegExpExecArray | null;
        while ((match = re.exec(child.value))) {
          // A bracketed number is only interactive when the backend supplied
          // traceable metadata for that exact number. Never manufacture a
          // disabled "citation" control for model-invented references.
          if (!validNumbers.has(match[1])) continue;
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
    return visit;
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

const AUTH_ASSET_IMAGE_RE = /^\/api\/v1\/sources\/[^/]+\/assets\/[^/]+\/images\/.+/;
const RELATIVE_ASSET_IMAGE_RE = /^(?:\.\/)?([^/\\]+\.assets)\/images\/(.+)$/;
const authAssetBlobCache = new Map<string, {
  readers: number;
  controller: AbortController;
  url: Promise<string | null>;
}>();
const MarkdownLinkContext = React.createContext<{
  sourceIds: readonly string[];
  citationByNumber: ReadonlyMap<string, Citation>;
  onCitationClick?: (citation: Citation) => void;
}>({ sourceIds: [], citationByNumber: new Map() });

function safeDecode(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

function buildAuthAssetCandidates(src: string, sourceIds: readonly string[]): string[] {
  if (AUTH_ASSET_IMAGE_RE.test(src)) {
    return [src];
  }
  const match = RELATIVE_ASSET_IMAGE_RE.exec(src);
  if (!match || sourceIds.length === 0) {
    return [];
  }
  const assetsDir = encodeURIComponent(safeDecode(match[1]));
  const imagePath = safeDecode(match[2])
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/");
  return sourceIds.map(
    (sourceId) => `/api/v1/sources/${encodeURIComponent(sourceId)}/assets/${assetsDir}/images/${imagePath}`,
  );
}

function resolveAuthAssetUrl(src: string): string {
  const apiRoot = API_BASE.replace(/\/api\/v1\/?$/, "");
  return `${apiRoot}${src}`;
}

async function downloadAssetImage(candidate: string, signal: AbortSignal): Promise<string | null> {
  try {
    const token = getToken();
    const response = await fetch(resolveAuthAssetUrl(candidate), {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      signal,
    });
    if (!response.ok) return null;
    const blob = await response.blob();
    return signal.aborted ? null : URL.createObjectURL(blob);
  } catch {
    return null;
  }
}

function retainAssetImage(candidate: string) {
  let entry = authAssetBlobCache.get(candidate);
  if (!entry) {
    const controller = new AbortController();
    entry = { readers: 0, controller, url: downloadAssetImage(candidate, controller.signal) };
    authAssetBlobCache.set(candidate, entry);
  }
  const shared = entry;
  shared.readers++;
  return {
    url: shared.url,
    release() {
      if (--shared.readers > 0) return;
      authAssetBlobCache.delete(candidate);
      shared.controller.abort();
      void shared.url.then((url) => { if (url) URL.revokeObjectURL(url); });
    },
  };
}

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
  const { sourceIds } = React.useContext(MarkdownLinkContext);
  const [broken, setBroken] = React.useState(false);
  const src = typeof props.src === "string" ? props.src : "";
  const authCandidates = React.useMemo(
    () => buildAuthAssetCandidates(src, sourceIds),
    [src, sourceIds],
  );
  const isAuthAsset = authCandidates.length > 0;
  const external = /^(https?:|data:|blob:)/.test(src);
  const [loaded, setLoaded] = React.useState<{ candidate: string; url: string } | null>(null);
  const blobSrc = loaded && authCandidates.includes(loaded.candidate) ? loaded.url : null;

  React.useEffect(() => {
    setBroken(false);
    setLoaded(null);
    if (!isAuthAsset) return;
    let alive = true;
    let current: ReturnType<typeof retainAssetImage> | undefined;
    void (async () => {
      for (const candidate of authCandidates) {
        current = retainAssetImage(candidate);
        const url = await current.url;
        if (!alive) return;
        if (url) {
          setLoaded({ candidate, url });
          return;
        }
        current.release();
        current = undefined;
      }
      setBroken(true);
    })();
    return () => {
      alive = false;
      current?.release();
    };
  }, [authCandidates, isAuthAsset]);

  if (props["data-streaming-image"] === "true" || props["data-streaming-image"] === true) {
    return <ImageLoadingPlaceholder />;
  }
  if (broken || (!external && !isAuthAsset)) {
    return (
      <span className="my-1 inline-flex max-w-full items-center gap-1.5 rounded-md border border-dashed bg-muted/40 px-2 py-1 text-xs text-muted-foreground">
        {t("imageUnavailable", { alt: props.alt ?? "" })}
      </span>
    );
  }
  if (isAuthAsset && !blobSrc) {
    return <ImageLoadingPlaceholder authCandidate={authCandidates[0]} />;
  }
  // eslint-disable-next-line @next/next/no-img-element
  return (
    <img
      {...props}
      src={isAuthAsset ? (blobSrc ?? undefined) : src}
      alt={props.alt ?? t("image")}
      onError={() => setBroken(true)}
      className={cn("my-2 max-h-80 max-w-full rounded-md border", props.className)}
    />
  );
}

function MdLink({ href, children, ...props }: React.AnchorHTMLAttributes<HTMLAnchorElement>) {
  const t = useTranslations("Markdown");
  const { sourceIds, citationByNumber, onCitationClick } = React.useContext(MarkdownLinkContext);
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
          "relative -top-px mx-0.5 inline-flex size-[18px] items-center justify-center rounded-full bg-muted font-mono text-[10px] font-semibold leading-none text-muted-foreground no-underline outline-none transition-colors align-baseline focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1",
          citation ? "cursor-pointer hover:bg-muted-foreground/20 hover:text-foreground" : "cursor-default opacity-60",
        )}
        aria-label={citation ? t("openSource", { number: n }) : t("source", { number: n })}
        title={citation?.heading || t("source", { number: n })}
      >
        {children}
      </button>
    );
  }
  if (href && buildAuthAssetCandidates(href, sourceIds).length > 0) {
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
  streaming = false,
}: {
  content: string;
  citations?: Citation[];
  onCitationClick?: (citation: Citation) => void;
  streaming?: boolean;
}) {
  const citationByNumber = React.useMemo(() => {
    return new Map(
      (citations ?? [])
        .filter(
          (citation) => citation.kind !== "external"
            && Number.isInteger(citation.n)
            && citation.n > 0
            && Boolean(citation.chunk_id && citation.source_id),
        )
        .map((citation) => [String(citation.n), citation]),
    );
  }, [citations]);
  const citationPlugin = React.useMemo(
    () => remarkCitationLinks(new Set(citationByNumber.keys())),
    [citationByNumber],
  );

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
    () => ({ sourceIds: citationSourceIds, citationByNumber, onCitationClick }),
    [citationSourceIds, citationByNumber, onCitationClick],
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
}: {
  content: string;
}) {
  const blocks = React.useMemo(() => splitMarkdownBlocks(content), [content]);
  if (blocks.length <= 1) {
    return <MarkdownContent content={content} />;
  }
  return (
    <>
      {blocks.map((block, index) => (
        // 索引作 key 安全：blocks 由 content 纯函数派生，同一 content 顺序稳定。
        <div key={index} className="md-block">
          <MarkdownContent content={block} />
        </div>
      ))}
    </>
  );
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
