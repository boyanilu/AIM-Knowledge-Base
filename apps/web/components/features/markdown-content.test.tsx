// @vitest-environment jsdom

import * as React from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it, vi } from "vitest";

import { API_BASE } from "@/lib/api";
import { clearToken, setToken } from "@/lib/auth";
import type { Citation } from "@/lib/types";
import messages from "@/messages/zh-CN.json";
import { ChunkedMarkdown, MarkdownContent } from "./markdown-content";

function renderMarkdown(content: string, streaming = false, citations?: Citation[]) {
  return renderToStaticMarkup(
    <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
      <MarkdownContent content={content} streaming={streaming} citations={citations} />
    </NextIntlClientProvider>,
  );
}

it("keeps singleton PCD row lists literal while streaming and links the actual source", () => {
  const pcd = { index_id: "sheet", code: "PCD-T1-FX5-B", filename: "sheet.pdf", page: 1, row_no: 4 };
  const html = renderMarkdown(
    'row_numbers=[2]，{"outside_range_rows": [2]}，row_numbers ：\t[2]。'
      + ' `[2]` [2](https://example.org) \\sqrt[2]{9} 来源 [2]',
    true,
    [{ n: 2, source_id: "source", chunk_id: null, heading: "工况 4", snippet: "", score: 0, pcd }],
  );
  expect(html.match(/<button\b/g)).toHaveLength(1);
  expect(html).toContain('title="工况 4">原页 [2]</button>');
  expect(html).toContain("<code>[2]</code>");
  expect(html).toContain('href="https://example.org"');
  expect(html).toContain("\\sqrt[2]{9}");
});

describe("MarkdownContent math rendering", () => {
  it.each([
    { content: "\\sqrt[3]{8}=2 [3]", literal: "\\sqrt[3]{8}=2", streaming: false },
    { content: "\\sqrt [3]{8}=2 [3]", literal: "\\sqrt [3]{8}=2", streaming: false },
    { content: "\\[3] text [3]", literal: "\\[3] text", streaming: false },
    { content: "[3] \\(\\sqrt[3]", literal: "\\(\\sqrt[3]", streaming: true },
    { content: "[3] $\\sqrt[3]", literal: "$\\sqrt[3]", streaming: true },
    { content: "\\(\\sqrt[3]{8}=2\\) [3]", literal: "<mroot>", streaming: false },
  ])("links only the prose citation in $content", ({ content, literal, streaming }) => {
    const html = renderMarkdown(content, streaming, [
      { n: 3, chunk_id: "c3", source_id: "src", heading: "Third source", snippet: "", score: 1 },
    ]);
    expect(html).toContain(literal);
    expect(html.match(/<button\b/g)).toHaveLength(1);
    expect(html).toContain('title="Third source">3</button>');
  });

  it("renders the inline and display LaTeX used in issue #138", () => {
    const content = String.raw`行内公式：$A$。

$$
\frac{A}{1 + \frac{1}{n}} \times \frac{1}{n} = \frac{A}{n+1}
$$

$A^2 + A_i + \Delta + \alpha + \beta + \text{增长率 } 5.2% = 0.052$`;

    const html = renderMarkdown(content);

    expect(html).toContain('class="katex"');
    expect(html).toContain('class="katex-display"');
    expect(html).toContain("<mfrac>");
    expect(html).toContain("<msup>");
    expect(html).toContain("<msub>");
    expect(html).toContain("Δ");
    expect(html).toContain("α");
    expect(html).toContain("β");
    expect(html).toContain("增长率");
    expect(html).toContain("<mn>0.052</mn>");
  });

  it("keeps code examples literal and degrades invalid LaTeX without crashing", () => {
    const html = renderMarkdown("代码：`$A^2$`\n\n无效公式：$\\notARealCommand{x}$");

    expect(html).toContain("<code>$A^2$</code>");
    expect(html).toContain('mathcolor="#cc0000"');
    expect(html).toContain("\\notARealCommand{x}");
  });

  it("keeps rendering after repeated percent signs and even backslashes", () => {
    const html = renderMarkdown(String.raw`$12%% = 0.12$

$7 \\% = 0.34$`);

    expect(html).toContain("<mn>0.12</mn>");
    expect(html).toContain("<mn>0.34</mn>");
  });

  it("renders display math after large-document chunking", () => {
    const content = `${"x".repeat(4985)}\n\n$$\n\\frac{1}{n + 1}\n\n+ z + 1\n$$\n\n${"tail ".repeat(50)}`;
    const html = renderToStaticMarkup(
      <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
        <ChunkedMarkdown content={content} />
      </NextIntlClientProvider>,
    );

    expect(html).toContain('class="md-block"');
    expect(html).toContain('class="katex-display"');
    expect(html).toContain("<mfrac>");
    expect(html).toContain("<mi>z</mi>");
  });

  it("separates fused display math fences so following images and text render", () => {
    const content = `${"前文。".repeat(1800)}\n\n` + String.raw`$$
F _ {\mathrm{N}} = \sigma A\tag{b}
$$$$
\sigma = \frac {F _ {\mathrm{N}}}{A}\tag{2.1}
$$

![](/api/v1/sources/src-1/assets/doc.assets/images/page_3_image_10.jpg?publication=pub-1)

![](/api/v1/sources/src-1/assets/doc.assets/images/page_3_image_11.jpg?publication=pub-1)

公式后的正文。

$$
C = D\tag{2.2}
$$`;
    const html = renderToStaticMarkup(
      <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
        <ChunkedMarkdown content={content} />
      </NextIntlClientProvider>,
    );

    expect(html.match(/class="katex-display"/g)).toHaveLength(3);
    expect(html).not.toContain("katex-error");
    expect(html).toContain('data-auth-asset-loading="/api/v1/sources/src-1/assets/doc.assets/images/page_3_image_10.jpg?publication=pub-1"');
    expect(html).toContain('data-auth-asset-loading="/api/v1/sources/src-1/assets/doc.assets/images/page_3_image_11.jpg?publication=pub-1"');
    expect(html).toContain("公式后的正文。");
  });

  it("separates fused display math fences with CRLF line endings", () => {
    const content = "$$\r\nA = B\r\n$$$$\r\nC = D\r\n$$\r\n\r\n公式后的正文。";
    const html = renderMarkdown(content);

    expect(html.match(/class="katex-display"/g)).toHaveLength(2);
    expect(html).not.toContain("katex-error");
    expect(html).toContain("<mi>A</mi>");
    expect(html).toContain("<mi>C</mi>");
    expect(html).toContain("<p>公式后的正文。</p>");
  });

  it("does not rewrite fused dollar signs inside fenced code", () => {
    const html = renderMarkdown("```markdown\n$$$$\n![](doc.assets/images/figure.jpg)\n```");

    expect(html).toContain("$$$$");
    expect(html).toContain("![](doc.assets/images/figure.jpg)");
    expect(html).not.toContain("katex-display");
  });

  it("renders unambiguous parenthesis and bracket math delimiters", () => {
    const html = renderMarkdown(String.raw`行内：\(A^2 + \frac{A}{B}\)。

\[
\sum_{i=1}^{n} i = \frac{n(n+1)}{2}
\]`);

    expect(html).toContain('class="katex"');
    expect(html).toContain('class="katex-display"');
    expect(html).toContain("<msup>");
    expect(html).toContain("<mfrac>");
  });

  it("never promotes inline or fenced code to math", () => {
    const html = renderMarkdown("代码：`x`、`a+b`、`key=value`、`a/b`、`<div>`、`$HOME`。\n\n~~~sh\necho $HOME\n~~~");

    expect(html).not.toContain('class="katex"');
    expect(html).toContain("<code>x</code>");
    expect(html).toContain("<code>a+b</code>");
    expect(html).toContain("<code>key=value</code>");
    expect(html).toContain("&lt;div&gt;");
    expect(html).toContain("echo $HOME");
  });

  it("keeps escaped currency and incomplete streaming delimiters literal", () => {
    const html = renderMarkdown(String.raw`金额：\$100 到 \$120；流式半截：\(A^2 + \frac{A}{`);

    expect(html).not.toContain('class="katex"');
    expect(html).toContain("$100 到 $120");
    expect(html).toContain(String.raw`\(A^2 + \frac{A}{`);
  });

  it("keeps ordinary paired currency text out of math rendering", () => {
    const html = renderMarkdown(
      "价格从 $100 上涨到 $120，预算为 $100 + $20；变量：$HOME/$PATH；金额 $100，变量 $HOME；路径 $C:/tmp 和 $HOME/bin。",
    );

    expect(html).not.toContain('class="katex"');
    expect(html).toContain("价格从 $100 上涨到 $120，预算为 $100 + $20");
    expect(html).toContain("$HOME/$PATH");
    expect(html).toContain("金额 $100，变量 $HOME");
    expect(html).toContain("路径 $C:/tmp 和 $HOME/bin");
  });

  it("does not pair display delimiters across code", () => {
    const html = renderMarkdown("\\[\n```txt\n\\]\n```\n正文");

    expect(html).not.toContain('class="katex"');
    expect(html).toContain("<code class=\"language-txt\">\\]");
  });

  it("does not rewrite delimiters in link destinations or even-slash literals", () => {
    const html = renderMarkdown(String.raw`[docs](https://example.test/a\(b\))；字面量：\\(x\)。`);

    expect(html).toContain('href="https://example.test/a(b)"');
    expect(html).toContain(String.raw`\(x\)`);
    expect(html).not.toContain('class="katex"');
  });

  it("does not rewrite delimiters in reference definitions or autolinks", () => {
    const html = renderMarkdown(String.raw`[docs][ref]

[ref]: https://example.test/a\(b\)

<https://example.test/c\(d\)>`);

    expect(html).toContain('href="https://example.test/a(b)"');
    expect(html).toContain('href="https://example.test/c%5C(d%5C)"');
    expect(html).not.toContain('class="katex"');
  });

  it.each([
    {
      name: "relative path",
      content: "![图1](/api/v1/sources/src-1/assets/doc.assets/images/pa",
      hidden: "/api/v1/sources/src-1/assets/doc.assets/images/pa",
    },
    {
      name: "HTTPS URL split into an automatic link",
      content: "![图](https://example.com/pa",
      hidden: "https://example.com/pa",
    },
    {
      name: "formatted alt text",
      content: "![**示意**](data:image/png;base64,QUJD",
      hidden: "data:image/png;base64,QUJD",
    },
    {
      name: "parentheses in the filename",
      content: "![图](https://example.com/chart(1).pn",
      hidden: "https://example.com/chart(1).pn",
    },
    { name: "open alt text", content: "![图", hidden: "![图" },
    { name: "closed alt text", content: "![图]", hidden: "![图]" },
    { name: "open destination", content: "![图](", hidden: "![图](" },
  ])("shows a spinner instead of an incomplete streamed image: $name", ({ content, hidden }) => {
    const html = renderMarkdown(`前文\n\n${content}`, true);

    expect(html).toContain("前文");
    expect(html).toContain('data-image-loading="true"');
    expect(html).toContain('role="status"');
    expect(html).toContain('aria-label="图片加载中"');
    expect(html).toContain("animate-spin");
    expect(html).not.toContain(hidden);
  });

  it.each([
    {
      name: "escaped image marker",
      content: String.raw`\![图](/draft`,
      streaming: true,
      visible: ["![图](/draft"],
    },
    {
      name: "ordinary text after a newline",
      content: "![图](/draft\n正文",
      streaming: true,
      visible: ["![图](/draft", "正文"],
    },
    {
      name: "user-written image matching the former internal URL",
      content: "![图](#streaming-image-loading)",
      streaming: false,
      visible: ["图片：图"],
    },
  ])("preserves non-image content: $name", ({ content, streaming, visible }) => {
    const html = renderMarkdown(content, streaming);

    expect(html).not.toContain('data-image-loading="true"');
    for (const text of visible) expect(html).toContain(text);
  });

  it("treats authenticated source asset images as loadable while keeping bare relative paths unavailable", () => {
    const html = renderMarkdown(
      "![图1](/api/v1/sources/src-1/assets/doc.assets/images/page_1.jpg)\n\n![图2](doc.assets/images/page_2.jpg)",
    );

    expect(html).toContain('data-auth-asset-loading="/api/v1/sources/src-1/assets/doc.assets/images/page_1.jpg"');
    expect(html).toContain("图片：图2");
  });

  it("keeps streamed figure aliases inert until the server replaces them", () => {
    const html = renderMarkdown("![图](#fig-1) [查看图源](#fig-1) [另一图](#fig-2#source)", true);
    expect(html).toContain('data-image-loading="true"');
    expect(html).toContain("查看图源");
    expect(html).not.toMatch(/#fig-|<img|<a |<button|见原文件/);
    expect(renderMarkdown("[文档锚点](#fig-1)")).toContain('href="#fig-1"');
  });

  it("resolves bare relative asset image links when citation source_ids are provided", () => {
    const html = renderToStaticMarkup(
      <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
        <MarkdownContent
          content="![图1-1](doc（一）.assets/images/page_2_image_8.jpg)"
          citations={[{ n: 1, chunk_id: "c1", source_id: "src-1", source_name: "导弹总体设计", heading: "1.2.1 坐标系", snippet: "", score: 1 }]}
        />
      </NextIntlClientProvider>,
    );

    expect(html).toContain(
      'data-auth-asset-loading="/api/v1/sources/src-1/assets/doc%EF%BC%88%E4%B8%80%EF%BC%89.assets/images/page_2_image_8.jpg"',
    );
  });

  const reference = String.raw`See [\[IMG-1\]](#mineru-inline-p2-img-1).`;
  const anchor = '<a id="mineru-inline-p2-img-1"></a>';
  const caption = `${anchor}\n[IMG-1]`;
  const spacedCaption = ` ${anchor}\r\n [IMG-1] `;

  it.each([caption, spacedCaption])("links only rendered MinerU captions for %s", (figure) => {
    const html = renderMarkdown(`${reference}\n\n${figure}`);
    expect(html).toContain('data-mineru-image="mineru-inline-p2-img-1"');
    expect(html).toContain("<button");
    expect(html).not.toContain("katex");
  });

  it.each([
    "```html\n" + caption + "\n```",
    "~~~\n" + caption + "\n~~~",
    "`sample\n" + caption + "\nend`",
    `${anchor}\n\n[IMG-1]`,
    `ordinary paragraph\n${caption}`,
  ])("keeps MinerU labels plain when only a non-caption matches %s", (sample) => {
    const html = renderMarkdown(`${reference}\n\n${sample}`, true);
    expect(html).toContain("See [IMG-1].");
    expect(html).not.toContain("data-mineru-image");
    expect(html).not.toContain("<button");
  });

  it("locates a MinerU inline figure across blocks by document and page", async () => {
    const link = String.raw`Click [\[IMG-1\]](#mineru-inline-p2-img-1) to begin.`;
    const figure = spacedCaption + "\n\n![](images/page_1_image_3.webp)";
    const firstPage = figure.replace("p2-img", "p1-img").replace("page_1", "page_0");
    const container = document.body.appendChild(document.createElement("div"));
    const root = createRoot(container);
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    try {
      await React.act(() => root.render(
        <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
          <MarkdownContent content={figure} />
          <ChunkedMarkdown content={`${firstPage}\n\n${"x".repeat(5000)} ${link}\n\n${figure}`} />
        </NextIntlClientProvider>,
      ));
      const blocks = container.querySelectorAll(".md-block");
      expect(blocks).toHaveLength(2);
      expect(container.textContent).not.toContain("<a id=");
      const trigger = blocks[0].querySelector("button");
      expect(trigger?.textContent).toBe("[IMG-1]");
      const target = blocks[1].querySelector("p")!;
      expect(target.textContent).toBe("[IMG-1]");
      target.scrollIntoView = vi.fn();
      trigger!.click();
      expect(target.scrollIntoView).toHaveBeenCalledOnce();
      expect(document.activeElement).toBe(target);
      await React.act(() => root.render(
        <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
          <MarkdownContent content={figure} />
          <ChunkedMarkdown content={`${firstPage}\n\n${"x".repeat(5000)} ${link}\n\n~~~\n${caption}\n~~~`} />
        </NextIntlClientProvider>,
      ));
      expect(container.querySelector(".md-block button")).toBeNull();
      expect(container.querySelector(".md-block")?.textContent).toContain("Click [IMG-1]");
    } finally {
      await React.act(() => root.unmount());
      container.remove();
      vi.unstubAllGlobals();
    }
  });

  it("renders a standalone MinerU reference without its figure as plain text", () => {
    const html = renderMarkdown(String.raw`See [\[IMG-2\]](#mineru-inline-p1-img-2).`);
    expect(html).toContain("See [IMG-2].");
    expect(html).not.toContain("<button");
    expect(html).not.toContain("katex");
  });

  it("keeps example anchors, unrelated HTML and ordinary links unchanged", () => {
    const html = renderMarkdown([
      '```html\n<a id="mineru-inline-p1-img-1"></a>\n[IMG-1]\n```',
      '<a id="other"></a>\n[IMG-1]',
      '[Appendix](#appendix)',
    ].join("\n\n"));
    expect(html).toContain("&lt;a id=&quot;mineru-inline-p1-img-1&quot;&gt;");
    expect(html).toContain("&lt;a id=&quot;other&quot;&gt;");
    expect(html).toContain('href="#appendix"');
  });

  it("shares image downloads until the last reader leaves and discards a late response", async () => {
    const image = "/api/v1/sources/s1/assets/doc.assets/images/page.png";
    const createObjectURL = vi.fn(() => "blob:shared");
    const revokeObjectURL = vi.fn();
    let finishDownload!: (response: Response) => void;
    const fetchImage = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(new Response("first image"))
      .mockImplementationOnce(() => new Promise((resolve) => { finishDownload = resolve; }));
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    vi.stubGlobal("fetch", fetchImage);
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL = createObjectURL;
      static revokeObjectURL = revokeObjectURL;
    });
    const container = document.createElement("div");
    const root = createRoot(container);
    const renderImages = (...sources: string[]) => React.act(() => root.render(
      <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
        <MarkdownContent content={sources.map((src) => `![](${src})`).join("\n\n")} />
      </NextIntlClientProvider>,
    ));

    try {
      const first = `${image}?publication=first`;
      await renderImages(first, first);
      expect(fetchImage).toHaveBeenCalledTimes(1);
      expect(container.querySelectorAll('img[src="blob:shared"]')).toHaveLength(2);
      await renderImages(first);
      expect(container.querySelectorAll('img[src="blob:shared"]')).toHaveLength(1);
      expect(revokeObjectURL).not.toHaveBeenCalled();

      await renderImages(`${image}?publication=second`);
      expect(revokeObjectURL).toHaveBeenCalledExactlyOnceWith("blob:shared");
      expect(fetchImage).toHaveBeenCalledTimes(2);
      await renderImages();
      expect(fetchImage.mock.calls[1][1]?.signal?.aborted).toBe(true);
      await React.act(() => finishDownload(new Response("late image")));
      expect(createObjectURL).toHaveBeenCalledTimes(1);
    } finally {
      await React.act(() => root.unmount());
      vi.unstubAllGlobals();
    }
  });

  it("opens an authenticated image link from a Markdown table on demand", async () => {
    const path = "/api/v1/sources/s1/assets/notes.assets/images/figure.png?publication=p1";
    const fetchImage = vi.fn<typeof fetch>().mockResolvedValue(new Response("test image"));
    const revokeObjectURL = vi.fn();
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    vi.stubGlobal("fetch", fetchImage);
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL = () => "blob:figure";
      static revokeObjectURL = revokeObjectURL;
    });
    const container = document.body.appendChild(document.createElement("div"));
    const root = createRoot(container);
    setToken("test-session");
    try {
      const markdown = [
        "| Image | Reference |", "| --- | --- |",
        `| [Open original](${path}) | [Docs](https://example.test/docs) |`,
      ].join("\n");
      await React.act(() => root.render(
        <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
          <MarkdownContent content={markdown} />
        </NextIntlClientProvider>,
      ));
      expect(container.querySelector("td:last-child a")?.getAttribute("href")).toBe("https://example.test/docs");
      expect(fetchImage).not.toHaveBeenCalled();
      const trigger = container.querySelector<HTMLButtonElement>("table button");
      expect(trigger?.textContent).toBe("Open original");
      await React.act(() => trigger!.click());
      expect(fetchImage).toHaveBeenCalledExactlyOnceWith(`${API_BASE}${path}`, expect.objectContaining({
        headers: { Authorization: "Bearer test-session" },
      }));
      expect(document.querySelector('[role="dialog"] img')?.getAttribute("src")).toBe("blob:figure");
      await React.act(() => {
        document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      });
      expect(document.querySelector('[role="dialog"]')).toBeNull();
      expect(revokeObjectURL).toHaveBeenCalledExactlyOnceWith("blob:figure");
    } finally {
      await React.act(() => root.unmount());
      container.remove();
      clearToken();
      vi.unstubAllGlobals();
    }
  });
});
