"use strict";
// These pages are local files with no Node bridge. Display values never select a library.
{
  const query = new URLSearchParams(location.search);
  const product = query.get("product");
  const image = query.get("icon");
  const icon = document.getElementById("brand-icon");
  if (product) {
    const manager = document.getElementById("list-header");
    document.title = product + (manager ? " · 本机知识库" : "");
    document.getElementById("product").textContent = product;
    if (manager) {
      document.getElementById("add").hidden = true;
      manager.querySelector("h1").textContent = "本机知识库";
      manager.querySelector("p").textContent = "此版本使用独立的本机数据目录。";
    }
  }
  if (image?.startsWith("file:///")) {
    document.body.classList.add("custom-icon");
    icon.src = image;
    icon.alt = product;
  } else {
    icon.src = "./shanghuo.png";
  }
}
