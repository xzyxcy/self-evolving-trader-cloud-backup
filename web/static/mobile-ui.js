(() => {
  const narrow = window.matchMedia('(max-width: 900px)');
  const button = document.getElementById('sideBtn');
  if (!button) return;
  const original = button.onclick;
  const text = [...button.childNodes].find(node => node.nodeType === Node.TEXT_NODE && node.textContent.trim());
  function update() {
    if (text) text.textContent = narrow.matches ? '详情' : '侧栏';
    button.title = narrow.matches ? '查看下方决策、持仓和设置' : '收起 / 展开右栏';
    button.setAttribute('aria-label', button.title);
  }
  button.onclick = function(event) {
    if (narrow.matches) document.getElementById('side').scrollIntoView({block:'start', behavior:'smooth'});
    else if (original) original.call(this, event);
  };
  narrow.addEventListener('change',update);
  update();
})();
