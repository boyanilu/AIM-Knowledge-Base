"use strict";
// These pages are local files with no Node bridge. Display values never select a library.
{
  const query = new URLSearchParams(location.search);
  const product = query.get("product");
  const image = query.get("icon");
  const localOnly = query.get("localOnly") === "1";
  const icon = document.getElementById("brand-icon");
  if (product) {
    const manager = document.getElementById("list-header");
    document.title = product + (manager ? (localOnly ? " · 本机知识库" : " · 工作区连接") : "");
    document.getElementById("product").textContent = product;
    if (manager && localOnly) {
      document.getElementById("add").hidden = true;
      manager.querySelector("h1").textContent = "本机知识库";
      manager.querySelector("p").textContent = "此版本使用独立的本机数据目录。";
    }
  }
  // pathToFileURL produces file:///C:/... for drives and file://server/... for UNC shares.
  const custom = image && URL.parse(image)?.protocol === "file:";
  const wordmark = localOnly && !custom;
  document.body.classList.toggle("custom-icon", !wordmark);
  icon.src = custom ? image : wordmark ? "./wordmark.png" : "./aim.png";
  icon.alt = product || "";
}
