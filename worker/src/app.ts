import cors from "cors";
import express, { type NextFunction, type Request, type Response } from "express";
import QRCode from "qrcode";
import {
  createCategory,
  createProduct,
  createTable,
  deleteCategory,
  deleteProduct,
  getDailyDishCatalog,
  getDishes,
  getProducts,
  getTable,
  listOrders,
  listTables,
  saveDishes,
  saveOrder,
  setTableActive,
  StoreInputError,
  StoreNotFoundError,
  updateOrder,
  updateProductPrices,
  type OrderItem,
  type OrderRecord,
} from "./store.js";

const app = express();
const encoder = new TextEncoder();
const tokenLifetimeSeconds = 8 * 60 * 60;
const requestWindows = new Map<string, { count: number; resetAt: number }>();
const isWorker =
  (globalThis as typeof globalThis & { __CLOUDFLARE_WORKER__?: boolean }).__CLOUDFLARE_WORKER__ === true;

function isAllowedOrigin(origin?: string): boolean {
  if (!origin) return true;
  const configured = process.env.PUBLIC_SITE_ORIGIN?.trim();
  if (configured && origin === configured) return true;
  if (origin === "http://localhost:5000" || origin === "http://127.0.0.1:5000") return true;
  try {
    return new URL(origin).hostname.endsWith(".replit.dev");
  } catch {
    return false;
  }
}

app.use(cors({
  origin(origin, callback) {
    callback(null, isAllowedOrigin(origin) ? origin || true : false);
  },
  methods: ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
  allowedHeaders: ["Content-Type", "Authorization"],
  maxAge: 600,
}));
app.use(express.json({ limit: "32kb" }));

function rateLimit(maximum: number, windowMs: number) {
  return (req: Request, res: Response, next: NextFunction) => {
    const forwarded = req.headers["cf-connecting-ip"] || req.headers["x-forwarded-for"];
    const ip = Array.isArray(forwarded) ? forwarded[0] : String(forwarded || "unknown").split(",")[0].trim();
    const now = Date.now();
    const existing = requestWindows.get(ip);
    if (!existing || now >= existing.resetAt) {
      requestWindows.set(ip, { count: 1, resetAt: now + windowMs });
      return next();
    }
    existing.count += 1;
    if (existing.count > maximum) {
      return res.status(429).json({ ok: false, error: "Too many requests. Try again shortly." });
    }
    return next();
  };
}

function base64UrlEncode(value: string | Uint8Array): string {
  const bytes = typeof value === "string" ? encoder.encode(value) : value;
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

function base64UrlDecode(value: string): Uint8Array<ArrayBuffer> {
  const padded = value.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - value.length % 4) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(new ArrayBuffer(binary.length));
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  return bytes;
}

async function signingKey(): Promise<CryptoKey> {
  const secret = process.env.SESSION_SECRET?.trim();
  if (!secret || secret.length < 32) throw new Error("SESSION_SECRET must contain at least 32 characters.");
  return crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign", "verify"],
  );
}

async function createAdminToken(): Promise<string> {
  const now = Math.floor(Date.now() / 1000);
  const payload = base64UrlEncode(JSON.stringify({ sub: "admin", iat: now, exp: now + tokenLifetimeSeconds }));
  const signature = new Uint8Array(await crypto.subtle.sign("HMAC", await signingKey(), encoder.encode(payload)));
  return `${payload}.${base64UrlEncode(signature)}`;
}

async function isValidAdminToken(token: string): Promise<boolean> {
  try {
    const [payload, signature, extra] = token.split(".");
    if (!payload || !signature || extra) return false;
    const valid = await crypto.subtle.verify(
      "HMAC",
      await signingKey(),
      base64UrlDecode(signature),
      encoder.encode(payload),
    );
    if (!valid) return false;
    const claims = JSON.parse(new TextDecoder().decode(base64UrlDecode(payload))) as { sub?: unknown; exp?: unknown };
    return claims.sub === "admin" && typeof claims.exp === "number" && claims.exp > Math.floor(Date.now() / 1000);
  } catch {
    return false;
  }
}

function constantTimeEqual(left: string, right: string): boolean {
  if (left.length !== right.length) return false;
  let difference = 0;
  for (let index = 0; index < left.length; index += 1) {
    difference |= left.charCodeAt(index) ^ right.charCodeAt(index);
  }
  return difference === 0;
}

function requireAdmin(req: Request, res: Response, next: NextFunction) {
  const authorization = req.headers.authorization || "";
  const token = authorization.startsWith("Bearer ") ? authorization.slice(7) : "";
  void isValidAdminToken(token).then((valid) => {
    if (!valid) return res.status(401).json({ ok: false, error: "Authentication required" });
    return next();
  }).catch(() => res.status(401).json({ ok: false, error: "Authentication required" }));
}

function escapeHtml(value: unknown): string {
  return String(value).replace(/[&<>"']/g, (character) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    "\"": "&quot;",
    "'": "&#39;",
  })[character]!);
}

function parseTableNumber(value: unknown): number | null {
  if (typeof value === "boolean") return null;
  const number = typeof value === "number" ? value : typeof value === "string" && /^\d+$/.test(value.trim()) ? Number(value) : NaN;
  return Number.isInteger(number) && number >= 1 && number <= 9999 ? number : null;
}

function algeriaDateTime(): string {
  return new Intl.DateTimeFormat("fr-DZ", {
    timeZone: "Africa/Algiers",
    dateStyle: "short",
    timeStyle: "short",
  }).format(new Date());
}

function orderNumber(): string {
  const timestamp = Date.now().toString(36).toUpperCase();
  return `VG-${timestamp}-${crypto.randomUUID().slice(0, 4).toUpperCase()}`;
}

async function sendTelegramMessage(text: string): Promise<boolean> {
  const token = process.env.TELEGRAM_BOT_TOKEN?.trim();
  const chatId = process.env.TELEGRAM_CHAT_ID?.trim();
  if (!token || !chatId) return false;
  try {
    const response = await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id: chatId, text, parse_mode: "HTML" }),
    });
    const result = await response.json() as { ok?: unknown };
    return response.ok && result.ok === true;
  } catch (error) {
    console.error("Telegram order notification failed.", error instanceof Error ? error.name : "unknown error");
    return false;
  }
}

async function notifyOrder(order: OrderRecord): Promise<boolean> {
  const itemLines = order.items.map((item) => {
    const price = item.lineTotal === null ? "حسب الطلب" : `${item.lineTotal.toLocaleString("fr-DZ")} DA`;
    return `• ${escapeHtml(item.name)} × ${item.quantity} — ${price}`;
  }).join("\n");
  const total = `${order.total.toLocaleString("fr-DZ")} DA`;
  const payment = order.paymentMethod === "cash_on_delivery" ? "الدفع عند الاستلام" : "الدفع في المطعم";
  const message = [
    "🛍️ <b>طلب جديد — VIENDO GRILL</b>",
    `🔖 <b>رقم الطلب:</b> ${escapeHtml(order.orderNumber)}`,
    `📅 ${escapeHtml(algeriaDateTime())}`,
    ...(order.tableNumber ? [`🍽️ <b>الطاولة:</b> ${order.tableNumber}`] : []),
    `👤 <b>الاسم:</b> ${escapeHtml(order.customerName)}`,
    ...(order.phone ? [`📞 <b>الهاتف:</b> ${escapeHtml(order.phone)}`] : []),
    ...(order.address ? [`📍 <b>العنوان:</b> ${escapeHtml(order.address)}`] : []),
    ...(order.notes ? [`📝 <b>ملاحظة:</b> ${escapeHtml(order.notes)}`] : []),
    "",
    "<b>المنتجات:</b>",
    itemLines,
    `💰 <b>المجموع:</b> ${total}`,
    `💳 <b>طريقة الدفع:</b> ${payment}`,
  ].join("\n");
  return sendTelegramMessage(message);
}

function validationStatus(error: unknown): number {
  if (error instanceof StoreInputError) return 400;
  if (error instanceof StoreNotFoundError) return 404;
  return 503;
}

function safeError(error: unknown, fallback: string): string {
  if (error instanceof StoreInputError || error instanceof StoreNotFoundError) return error.message;
  console.error(fallback, error instanceof Error ? error.name : "unknown error");
  return fallback;
}

function validOrderItems(value: unknown): value is Array<Record<string, unknown>> {
  return Array.isArray(value) && value.length >= 1 && value.length <= 40 &&
    value.every((item) => Boolean(item) && typeof item === "object" && !Array.isArray(item));
}

function normalizeCustomer(value: unknown, field: string, min: number, max: number, required = true): string {
  const text = typeof value === "string" ? value.trim() : "";
  if ((!text && required) || text.length > max || (required && text.length < min)) {
    throw new StoreInputError(`${field} is invalid.`);
  }
  return text;
}

async function buildQrOrder(input: unknown): Promise<Omit<OrderRecord, "id" | "orderNumber" | "createdAt" | "status">> {
  if (!input || typeof input !== "object" || Array.isArray(input)) throw new StoreInputError("Order details are required.");
  const body = input as Record<string, unknown>;
  const tableNumber = parseTableNumber(body.tableNumber);
  if (tableNumber === null) throw new StoreInputError("A valid table number is required.");
  const table = await getTable(tableNumber);
  if (!table?.active) throw new StoreNotFoundError("This table is unavailable.");
  const customerName = normalizeCustomer(body.customerName, "Customer name", 2, 100);
  const notes = normalizeCustomer(body.notes, "Order notes", 0, 500, false);
  if (!validOrderItems(body.items)) throw new StoreInputError("Add at least one menu item.");
  const catalog = await getProducts();
  const byId = new Map(catalog.products.map((product) => [product.id, product]));
  const quantities = new Map<string, number>();
  for (const item of body.items) {
    const productId = typeof item.productId === "string" ? item.productId : "";
    const quantity = item.quantity;
    if (!productId || typeof quantity !== "number" || !Number.isInteger(quantity) || quantity < 1 || quantity > 99) {
      throw new StoreInputError("Invalid menu item or quantity.");
    }
    const totalQuantity = (quantities.get(productId) || 0) + quantity;
    if (totalQuantity > 99) throw new StoreInputError("Item quantity is too high.");
    quantities.set(productId, totalQuantity);
  }
  const items: OrderItem[] = [];
  let total = 0;
  for (const [productId, quantity] of quantities) {
    const product = byId.get(productId);
    if (!product) throw new StoreInputError("Invalid menu item.");
    const lineTotal = product.price * quantity;
    total += lineTotal;
    items.push({ productId, name: product.name, quantity, unitPrice: product.price, lineTotal });
  }
  return {
    tableNumber,
    source: "table_qr",
    customerName,
    phone: "",
    address: "",
    notes,
    items,
    total,
    paymentMethod: "pay_at_restaurant",
  };
}

async function buildWebsiteOrder(input: unknown): Promise<Omit<OrderRecord, "id" | "orderNumber" | "createdAt" | "status">> {
  if (!input || typeof input !== "object" || Array.isArray(input)) throw new StoreInputError("Order details are required.");
  const body = input as Record<string, unknown>;
  const customerName = normalizeCustomer(body.customerName, "Customer name", 2, 100);
  const phone = normalizeCustomer(body.phone, "Phone number", 6, 32);
  const address = normalizeCustomer(body.address, "Address", 0, 300, false);
  const notes = normalizeCustomer(body.notes, "Order notes", 0, 500, false);
  if (!validOrderItems(body.items)) throw new StoreInputError("Add at least one menu item.");
  const catalog = await getProducts();
  const byId = new Map(catalog.products.map((product) => [product.id, product]));
  const byName = new Map(catalog.products.map((product) => [product.name.trim().toLocaleLowerCase(), product]));
  const items: OrderItem[] = [];
  let total = 0;
  for (const item of body.items) {
    const name = normalizeCustomer(item.name, "Item name", 1, 180);
    const quantity = item.quantity;
    if (typeof quantity !== "number" || !Number.isInteger(quantity) || quantity < 1 || quantity > 99) {
      throw new StoreInputError("Invalid menu item quantity.");
    }
    const productId = typeof item.productId === "string" ? item.productId : "";
    if (productId && !byId.has(productId)) throw new StoreInputError("Unknown menu product.");
    const product = (productId ? byId.get(productId) : undefined) || byName.get(name.toLocaleLowerCase());
    if (product) {
      const lineTotal = product.price * quantity;
      total += lineTotal;
      items.push({ productId: product.id, name: product.name, quantity, unitPrice: product.price, lineTotal });
      continue;
    }
    const price = item.price;
    if (price !== null && price !== undefined &&
      (typeof price !== "number" || !Number.isSafeInteger(price) || price < 0 || price > 1_000_000_000)) {
      throw new StoreInputError("Invalid menu item price.");
    }
    const lineTotal = typeof price === "number" ? price * quantity : null;
    if (lineTotal !== null) total += lineTotal;
    items.push({ productId: null, name, quantity, unitPrice: typeof price === "number" ? price : null, lineTotal });
  }
  return {
    tableNumber: null,
    source: "website",
    customerName,
    phone,
    address,
    notes,
    items,
    total,
    paymentMethod: "cash_on_delivery",
  };
}

async function persistAndNotify(
  input: Omit<OrderRecord, "id" | "orderNumber" | "createdAt" | "status">,
): Promise<{ order: OrderRecord; notificationSent: boolean }> {
  const now = new Date().toISOString();
  const order: OrderRecord = {
    ...input,
    id: crypto.randomUUID(),
    orderNumber: orderNumber(),
    status: "new",
    createdAt: now,
  };
  const savedOrder = await saveOrder(order);
  const notificationSent = await notifyOrder(savedOrder);
  return { order: savedOrder, notificationSent };
}

app.get("/api/health", (_req, res) => res.json({ ok: true, service: "viendo-grill-api" }));

app.get("/api/admin/session", async (req, res) => {
  const authorization = req.headers.authorization || "";
  const token = authorization.startsWith("Bearer ") ? authorization.slice(7) : "";
  return res.json({ authenticated: await isValidAdminToken(token) });
});

app.post("/api/admin/login", rateLimit(10, 60_000), async (req, res) => {
  const configuredPassword = process.env.ADMIN_PASSWORD?.trim();
  if (!configuredPassword || !process.env.SESSION_SECRET) {
    return res.status(503).json({ ok: false, error: "Admin login is not configured." });
  }
  const password = req.body?.password;
  if (typeof password !== "string" || !constantTimeEqual(password, configuredPassword)) {
    return res.status(401).json({ ok: false, error: "Invalid password" });
  }
  try {
    return res.json({ ok: true, token: await createAdminToken() });
  } catch {
    return res.status(503).json({ ok: false, error: "Admin login is not configured." });
  }
});

app.post("/api/admin/logout", (_req, res) => res.json({ ok: true }));

app.get("/api/products", async (_req, res) => {
  try {
    return res.json(await getProducts());
  } catch (error) {
    return res.status(503).json({ ok: false, error: safeError(error, "The menu could not be loaded.") });
  }
});

app.put("/api/products", requireAdmin, async (req, res) => {
  try {
    return res.json(await updateProductPrices(req.body?.prices));
  } catch (error) {
    return res.status(validationStatus(error)).json({ ok: false, error: safeError(error, "Product prices could not be saved.") });
  }
});

app.post("/api/admin/products", requireAdmin, async (req, res) => {
  try {
    return res.status(201).json(await createProduct(req.body));
  } catch (error) {
    return res.status(validationStatus(error)).json({ ok: false, error: safeError(error, "Product could not be saved.") });
  }
});

app.delete("/api/admin/products/:productId", requireAdmin, async (req, res) => {
  try {
    const deleted = await deleteProduct(String(req.params.productId));
    if (!deleted) return res.status(404).json({ ok: false, error: "Product not found." });
    return res.json({ ok: true, deleted: req.params.productId });
  } catch (error) {
    return res.status(503).json({ ok: false, error: safeError(error, "Product could not be removed.") });
  }
});

app.post("/api/admin/categories", requireAdmin, async (req, res) => {
  try {
    return res.status(201).json(await createCategory(req.body));
  } catch (error) {
    return res.status(validationStatus(error)).json({ ok: false, error: safeError(error, "Category could not be saved.") });
  }
});

app.delete("/api/admin/categories/:categoryId", requireAdmin, async (req, res) => {
  try {
    const result = await deleteCategory(String(req.params.categoryId));
    if (!result) return res.status(404).json({ ok: false, error: "Category not found." });
    return res.json(result);
  } catch (error) {
    return res.status(503).json({ ok: false, error: safeError(error, "Category and its products could not be removed.") });
  }
});

app.get("/api/dish", async (_req, res) => {
  try {
    return res.json(await getDishes());
  } catch (error) {
    return res.status(503).json({ ok: false, error: safeError(error, "Daily dishes could not be loaded.") });
  }
});

app.put("/api/dish", requireAdmin, async (req, res) => {
  try {
    return res.json(await saveDishes(req.body));
  } catch (error) {
    return res.status(validationStatus(error)).json({ ok: false, error: safeError(error, "Daily dishes could not be saved.") });
  }
});

app.get("/api/admin/tables", requireAdmin, async (_req, res) => {
  try {
    return res.json({ tables: await listTables() });
  } catch (error) {
    return res.status(503).json({ ok: false, error: safeError(error, "Table storage is temporarily unavailable.") });
  }
});

app.post("/api/admin/tables", requireAdmin, async (req, res) => {
  const number = parseTableNumber(req.body?.number);
  if (number === null) return res.status(400).json({ ok: false, error: "Enter a table number from 1 to 9999." });
  try {
    return res.status(201).json({ ok: true, table: await createTable(number) });
  } catch (error) {
    return res.status(validationStatus(error)).json({ ok: false, error: safeError(error, "Table could not be saved.") });
  }
});

app.patch("/api/admin/tables/:number", requireAdmin, async (req, res) => {
  const number = parseTableNumber(req.params.number);
  const active = req.body?.active;
  if (number === null || typeof active !== "boolean") {
    return res.status(400).json({ ok: false, error: "A valid table number and active state are required." });
  }
  try {
    const table = await setTableActive(number, active);
    if (!table) return res.status(404).json({ ok: false, error: "Table not found." });
    return res.json({ ok: true, table });
  } catch (error) {
    return res.status(503).json({ ok: false, error: safeError(error, "Table could not be updated.") });
  }
});

app.get("/api/public/tables/:number", async (req, res) => {
  const number = parseTableNumber(req.params.number);
  if (number === null) return res.status(404).json({ ok: false, error: "This table is unavailable." });
  try {
    const table = await getTable(number);
    if (!table?.active) return res.status(404).json({ ok: false, error: "This table is unavailable." });
    return res.json({ table: { number: table.number, active: true } });
  } catch (error) {
    return res.status(503).json({ ok: false, error: safeError(error, "Table ordering is temporarily unavailable.") });
  }
});

app.get("/api/admin/tables/:number/qr.svg", async (req, res) => {
  const number = parseTableNumber(req.params.number);
  if (number === null) return res.status(404).json({ ok: false, error: "Active table not found." });
  try {
    const table = await getTable(number);
    if (!table?.active) return res.status(404).json({ ok: false, error: "Active table not found." });
    const siteUrl = process.env.PUBLIC_SITE_URL?.trim();
    if (!siteUrl) throw new Error("PUBLIC_SITE_URL is not configured.");
    const menuUrl = new URL("menu.html", siteUrl);
    menuUrl.searchParams.set("table", String(number));
    const svg = await QRCode.toString(menuUrl.toString(), { type: "svg", errorCorrectionLevel: "M", margin: 3 });
    return res.type("image/svg+xml").set("Cache-Control", "no-store").send(svg);
  } catch (error) {
    return res.status(503).json({ ok: false, error: safeError(error, "QR code could not be generated.") });
  }
});

app.post("/api/orders", rateLimit(30, 60_000), async (req, res) => {
  try {
    const orderData = await buildQrOrder(req.body);
    const result = await persistAndNotify(orderData);
    return res.status(201).json({
      ok: true,
      orderId: result.order.id,
      orderNumber: result.order.orderNumber,
      total: result.order.total,
      items: result.order.items,
      notificationSent: result.notificationSent,
    });
  } catch (error) {
    return res.status(validationStatus(error)).json({ ok: false, error: safeError(error, "The order could not be saved. Please try again.") });
  }
});

app.post("/api/website-orders", rateLimit(20, 60_000), async (req, res) => {
  try {
    const orderData = await buildWebsiteOrder(req.body);
    const result = await persistAndNotify(orderData);
    return res.status(201).json({
      ok: true,
      orderId: result.order.id,
      orderNumber: result.order.orderNumber,
      total: result.order.total,
      items: result.order.items,
      notificationSent: result.notificationSent,
    });
  } catch (error) {
    return res.status(validationStatus(error)).json({ ok: false, error: safeError(error, "The order could not be saved. Please try again.") });
  }
});

app.get("/api/admin/orders", requireAdmin, async (req, res) => {
  const rawLimit = Number(req.query.limit ?? 100);
  const limit = Number.isInteger(rawLimit) ? Math.max(1, Math.min(rawLimit, 100)) : 100;
  try {
    return res.json({ orders: await listOrders(limit) });
  } catch (error) {
    return res.status(503).json({ ok: false, error: safeError(error, "Orders could not be loaded.") });
  }
});

app.patch("/api/admin/orders/:id", requireAdmin, async (req, res) => {
  try {
    const order = await updateOrder(String(req.params.id), req.body?.status);
    if (!order) return res.status(404).json({ ok: false, error: "Order not found." });
    return res.json(order);
  } catch (error) {
    return res.status(validationStatus(error)).json({ ok: false, error: safeError(error, "Order status could not be saved.") });
  }
});

app.get("/api/admin/overview", requireAdmin, async (_req, res) => {
  try {
    const [catalog, orders] = await Promise.all([getProducts(), listOrders(100)]);
    const statusCounts = Object.fromEntries(
      ["new", "confirmed", "preparing", "completed", "cancelled"].map((status) => [
        status,
        orders.filter((order) => order.status === status).length,
      ]),
    );
    return res.json({
      productCount: catalog.products.length,
      orderCount: orders.length,
      statusCounts,
      deliveredSales: orders.filter((order) => order.status === "completed").reduce((sum, order) => sum + order.total, 0),
      activeOrderValue: orders.filter((order) => ["new", "confirmed", "preparing"].includes(order.status)).reduce((sum, order) => sum + order.total, 0),
      recentOrders: orders.slice(0, 6),
    });
  } catch (error) {
    return res.status(503).json({ ok: false, error: safeError(error, "Dashboard data could not be loaded.") });
  }
});

app.post("/send-telegram", rateLimit(5, 60_000), async (req, res) => {
  const text = req.body?.text;
  if (typeof text !== "string" || !text.trim() || text.length > 3500) {
    return res.status(400).json({ ok: false, error: "A message of 1 to 3500 characters is required." });
  }
  const sent = await sendTelegramMessage(text);
  return sent
    ? res.json({ ok: true })
    : res.status(502).json({ ok: false, error: "Telegram message could not be sent." });
});

app.use((_req, res) => res.status(404).json({ ok: false, error: "Endpoint not found." }));

app.use((error: unknown, _req: Request, res: Response, _next: NextFunction) => {
  console.error("Unhandled API error.", error instanceof Error ? error.name : "unknown error");
  return res.status(500).json({ ok: false, error: "The request could not be completed." });
});

export { app, getDailyDishCatalog };
