async function applySavedMenuPrices() {
  const buttons = Array.from(document.querySelectorAll('button[onclick^="addToCart("]'));
  buttons.forEach(button => button.disabled = true);
  try {
    const response = await fetch(`/api/products?t=${Date.now()}`, { cache: 'no-store' });
    if (!response.ok) throw new Error('تعذر تحميل الأسعار المحفوظة. أعد تحميل الصفحة لاحقًا.');

    const data = await response.json();
    const productByName = new Map(data.products.map(product => [product.name, product]));
    for (const button of buttons) {
      const handler = button.getAttribute('onclick') || '';
      const match = handler.match(/^addToCart\('((?:\\.|[^'])*)'/);
      if (!match) throw new Error('تعذر مطابقة أحد المنتجات مع قائمة الأسعار.');
      const name = match[1].replace(/\\(['"\\])/g, '$1');
      const product = productByName.get(name);
      if (!product) throw new Error(`لا يوجد سعر محفوظ للمنتج: ${name}`);
      button.setAttribute(
        'onclick',
        `addToCart(${JSON.stringify(product.name)}, ${product.price}, ${JSON.stringify(product.id)})`
      );

      const item = button.closest('.menu-item-card') || button.parentElement?.parentElement;
      const price = item?.querySelector('span.text-secondary.font-display');
      const value = price && Array.from(price.childNodes).find(node => node.nodeType === Node.TEXT_NODE);
      if (value) value.nodeValue = `${product.price.toLocaleString('fr-DZ')} `;
    }
    if (data.error) {
      const warning = document.getElementById('menuPriceWarning');
      if (warning) {
        warning.textContent = 'تعذّر التحقق من آخر تحديث للأسعار. الأسعار المعروضة هي الأسعار المحلية الحالية.';
        warning.hidden = false;
      }
    }
  } catch (error) {
    console.warn('Menu prices:', error.message);
    const warning = document.getElementById('menuPriceWarning');
    if (warning) {
      warning.textContent = error.message;
      warning.hidden = false;
    }
  } finally {
    buttons.forEach(button => button.disabled = false);
  }
}

applySavedMenuPrices();
