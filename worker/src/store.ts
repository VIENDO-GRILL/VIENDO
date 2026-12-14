import seedProducts from "../../products.json";

export type Product = {
  id: string;
  name: string;
  price: number;
  categoryId: string;
  categoryName?: string;
  weight: string | null;
  sortOrder: number;
};

export type Category = {
  id: string;
  name: string;
  sortOrder: number;
};

export type TableRecord = {
  number: number;
  active: boolean;
  createdAt: string;
};

export type OrderItem = {
  productId: string | null;
  name: string;
  quantity: number;
  unitPrice: number | null;
  lineTotal: number | null;
};

export type OrderRecord = {
  id: string;
  orderNumber: string;
  tableNumber: number | null;
  source: "table_qr" | "website";
  customerName: string;
  phone: string;
  address: string;
  notes: string;
  items: OrderItem[];
  total: number;
  status: "new" | "confirmed" | "preparing" | "completed" | "cancelled";
  paymentMethod: "cash_on_delivery" | "pay_at_restaurant";
  createdAt: string;
};

type JsonRecord = Record<string, unknown>;

export class StoreInputError extends Error {}
export class StoreNotFoundError extends Error {}

const JSONBIN_API = "https://api.jsonbin.io/v3/b";
const DEFAULT_CATEGORIES: Category[] = [
  { id: "grillades", name: "GRILLADES", sortOrder: 0 },
  { id: "entrees-chaudes", name: "ENTRÉES CHAUDES", sortOrder: 1 },
  { id: "viandes-fumees", name: "VIANDES FUMÉES", sortOrder: 2 },
  { id: "salades", name: "SALADES", sortOrder: 3 },
  { id: "boissons", name: "BOISSONS", sortOrder: 4 },
];
const PRODUCT_WEIGHTS: Record<string, string> = {
  "product-001": "250g",
  "product-002": "250g",
  "product-003": "250g",
  "product-004": "200g",
  "product-005": "200g",
};
const DAILY_DISHES: Record<number, { name_ar: string; name_fr: string }> = {
  1: { name_ar: "كبدة مشرملة", name_fr: "Kebda Mecherrmla" },
  2: { name_ar: "مثوم", name_fr: "Mthom" },
  3: { name_ar: "طاجين زيتون باللحم", name_fr: "Tajine Zitoune Bil Lahm" },
  4: { name_ar: "دوارة الخروف", name_fr: "Dawara Kharuf" },
  5: { name_ar: "طاجين شطيطحة لحم", name_fr: "Tajine Chtitha Lahm" },
  6: { name_ar: "طاجين شطيطحة لسان", name_fr: "Tajine Chtitha Lsan" },
  7: { name_ar: "لوبية بالكرعين", name_fr: "Loubia Bil Kra'in" },
  8: { name_ar: "لوبية قرينية", name_fr: "Loubia Grinia" },
  9: { name_ar: "قناوية باللحم الخروف", name_fr: "Gnaouia Bil Lahm Kharuf" },
};

let authHeader: "X-Master-Key" | "X-Access-Key" = "X-Master-Key";
let writeQueue: Promise<void> = Promise.resolve();
let cachedRecord: { data: JsonRecord; expiresAt: number } | null = null;
let inFlightRead: Promise<JsonRecord> | null = null;
const CACHE_TTL_MS = 5000;

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function requiredConfig(name: string): string {
  const value = process.env[name]?.trim();
  if (!value) throw new Error(`${name} is not configured on the Worker.`);
  return value;
}

function isRecord(value: unknown): value is JsonRecord {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function objectOrEmpty(value: unknown): JsonRecord {
  return isRecord(value) ? value : {};
}

function defaultCategoryForProduct(productId: string): string {
  const number = Number(productId.split("-").at(-1));
  if ((number >= 1 && number <= 10) || number === 26 || number === 43) return "grillades";
  if (number >= 11 && number <= 22) return "entrees-chaudes";
  if (number >= 23 && number <= 25) return "viandes-fumees";
  if (number >= 27 && number <= 36) return "salades";
  return "boissons";
}

function defaultProducts(prices: unknown): Product[] {
  const savedPrices = objectOrEmpty(prices);
  return (seedProducts as Array<{ id: string; name: string; price: number }>).map((product, index) => {
    const savedPrice = savedPrices[product.id];
    return {
      id: product.id,
      name: product.name,
      price: Number.isSafeInteger(savedPrice) && Number(savedPrice) >= 0
        ? Number(savedPrice)
        : product.price,
      categoryId: defaultCategoryForProduct(product.id),
      weight: PRODUCT_WEIGHTS[product.id] || null,
      sortOrder: index + 1,
    };
  });
}

function settingsBinId(): string {
  return requiredConfig("JSONBIN_BIN_ID");
}

function ordersBinId(): string {
  return settingsBinId();
}

async function requestBin(binId: string, method: "GET" | "PUT", body?: JsonRecord): Promise<JsonRecord> {
  const key = requiredConfig("JSONBIN_API_KEY");
  const url = `${JSONBIN_API}/${encodeURIComponent(binId)}${method === "GET" ? "/latest" : ""}`;

  const send = (header: "X-Master-Key" | "X-Access-Key") =>
    fetch(url, {
      method,
      headers: new Headers({ [header]: key, ...(method === "PUT" ? { "Content-Type": "application/json" } : {}) }),
      ...(body ? { body: JSON.stringify(body) } : {}),
    });

  const retryDelays = [300, 800, 1600];
  let lastError: unknown = null;

  for (let attempt = 0; attempt <= retryDelays.length; attempt += 1) {
    try {
      let response = await send(authHeader);
      if ([400, 401, 403].includes(response.status)) {
        const alternate = authHeader === "X-Master-Key" ? "X-Access-Key" : "X-Master-Key";
        const retry = await send(alternate);
        if (retry.ok) {
          authHeader = alternate;
          response = retry;
        }
      }
      if (response.ok) {
        const result = await response.json() as { record?: unknown };
        return method === "GET" ? objectOrEmpty(result.record) : {};
      }
      lastError = new Error(`JSONBin request failed with HTTP ${response.status}.`);
      if (![429, 500, 502, 503, 504].includes(response.status) || attempt === retryDelays.length) {
        throw lastError;
      }
    } catch (error) {
      lastError = error;
      if (attempt === retryDelays.length) throw lastError;
    }
    await delay(retryDelays[attempt]);
  }
  throw lastError instanceof Error ? lastError : new Error("JSONBin request failed.");
}

async function readSettingsRecord(fresh = false): Promise<JsonRecord> {
  const now = Date.now();
  if (!fresh && cachedRecord && now < cachedRecord.expiresAt) {
    return structuredClone(cachedRecord.data);
  }
  if (!fresh && inFlightRead) {
    return structuredClone(await inFlightRead);
  }
  const promise = requestBin(settingsBinId(), "GET").then((record) => {
    cachedRecord = { data: structuredClone(record), expiresAt: Date.now() + CACHE_TTL_MS };
    return record;
  });
  if (!fresh) {
    inFlightRead = promise;
    try {
      return structuredClone(await promise);
    } finally {
      if (inFlightRead === promise) inFlightRead = null;
    }
  }
  return structuredClone(await promise);
}

async function writeSettingsRecord(record: JsonRecord): Promise<void> {
  await requestBin(settingsBinId(), "PUT", record);
  cachedRecord = { data: structuredClone(record), expiresAt: Date.now() + CACHE_TTL_MS };
}

async function readOrdersRecord(fresh = false): Promise<JsonRecord> {
  return readSettingsRecord(fresh);
}

async function writeOrdersRecord(record: JsonRecord): Promise<void> {
  await writeSettingsRecord(record);
}

function normalizedSettings(root: JsonRecord): JsonRecord & {
  products: Product[];
  categories: Category[];
  tables: TableRecord[];
  dishes: Array<Record<string, unknown>>;
} {
  const prices = objectOrEmpty(root.prices);
  const categories = Array.isArray(root.categories)
    ? root.categories as Category[]
    : structuredClone(DEFAULT_CATEGORIES);
  const products = Array.isArray(root.products)
    ? root.products as Product[]
    : defaultProducts(prices);
  const tables = Array.isArray(root.tables)
    ? root.tables as TableRecord[]
    : [{ number: 11, active: true, createdAt: new Date().toISOString() }];
  const legacyDish = isRecord(root.dish) ? [root.dish] : [];
  const dishes = Array.isArray(root.dishes)
    ? root.dishes as Array<Record<string, unknown>>
    : legacyDish;
  return { ...root, categories, products, tables, dishes };
}

async function withQueue<T>(operation: () => Promise<T>): Promise<T> {
  const currentQueue = writeQueue;
  let release!: () => void;
  const next = new Promise<void>((resolve) => { release = resolve; });
  const tail = currentQueue.then(() => next);
  writeQueue = tail;
  await currentQueue;
  try {
    return await operation();
  } finally {
    release();
    if (writeQueue === tail) writeQueue = Promise.resolve();
  }
}

async function mutateSettings<T>(operation: (store: ReturnType<typeof normalizedSettings>) => T | Promise<T>): Promise<T> {
  return withQueue(async () => {
    const store = normalizedSettings(await readSettingsRecord(true));
    const result = await operation(store);
    await writeSettingsRecord(store);
    return result;
  });
}

async function mutateOrders<T>(operation: (record: JsonRecord, orders: OrderRecord[]) => T | Promise<T>): Promise<T> {
  return withQueue(async () => {
    const root = await readOrdersRecord(true);
    const orders = Array.isArray(root.orders) ? root.orders as OrderRecord[] : [];
    const result = await operation(root, orders);
    await writeOrdersRecord(root);
    return result;
  });
}

export function getDailyDishCatalog() {
  return DAILY_DISHES;
}

export async function getProducts() {
  const store = normalizedSettings(await readSettingsRecord());
  const categories = store.categories
    .slice()
    .sort((a, b) => a.sortOrder - b.sortOrder || a.name.localeCompare(b.name));
  const categoryNames = new Map(categories.map((category) => [category.id, category.name]));
  const products = store.products
    .map((product) => ({ ...product, categoryName: categoryNames.get(product.categoryId) || "" }))
    .sort((a, b) => {
      const categoryOrder = (store.categories.find((item) => item.id === a.categoryId)?.sortOrder ?? 0) -
        (store.categories.find((item) => item.id === b.categoryId)?.sortOrder ?? 0);
      return categoryOrder || a.sortOrder - b.sortOrder || a.name.localeCompare(b.name);
    });
  return { products, categories, configured: true, storage: "JSONBin" };
}

export async function updateProductPrices(prices: unknown) {
  if (!isRecord(prices) || !Object.keys(prices).length) throw new StoreInputError("A prices object is required.");
  return mutateSettings((store) => {
    const ids = new Set(store.products.map((product) => product.id));
    for (const [id, price] of Object.entries(prices)) {
      if (!ids.has(id)) throw new StoreInputError("Unknown product.");
      if (typeof price !== "number" || !Number.isSafeInteger(price) || price < 0) {
        throw new StoreInputError("Prices must be non-negative whole numbers.");
      }
    }
    store.products = store.products.map((product) =>
      Object.hasOwn(prices, product.id) ? { ...product, price: prices[product.id] as number } : product,
    );
    store.prices = Object.fromEntries(store.products.map((product) => [product.id, product.price]));
    return { ok: true, updated: Object.keys(prices).length };
  });
}

export async function createProduct(input: unknown) {
  if (!isRecord(input)) throw new StoreInputError("Product details are required.");
  const name = typeof input.name === "string" ? input.name.trim() : "";
  const price = input.price;
  const categoryId = typeof input.categoryId === "string" ? input.categoryId : "";
  const weight = typeof input.weight === "string" ? input.weight.trim() : "";
  if (name.length < 2 || name.length > 100) throw new StoreInputError("Product name must contain 2 to 100 characters.");
  if (typeof price !== "number" || !Number.isSafeInteger(price) || price < 0 || price > 1_000_000_000) {
    throw new StoreInputError("Enter a non-negative whole-number price.");
  }
  if (weight.length > 20) throw new StoreInputError("Weight must be 20 characters or fewer.");
  return mutateSettings((store) => {
    if (!store.categories.some((category) => category.id === categoryId)) throw new StoreNotFoundError("Category not found.");
    const product: Product = {
      id: `product-${crypto.randomUUID()}`,
      name,
      price,
      categoryId,
      weight: weight || null,
      sortOrder: Math.max(0, ...store.products.filter((item) => item.categoryId === categoryId).map((item) => item.sortOrder)) + 1,
    };
    store.products.push(product);
    return { ok: true, product };
  });
}

export async function deleteProduct(productId: string) {
  return mutateSettings((store) => {
    const before = store.products.length;
    store.products = store.products.filter((product) => product.id !== productId);
    if (store.products.length === before) return false;
    return true;
  });
}

export async function createCategory(input: unknown) {
  const name = isRecord(input) && typeof input.name === "string" ? input.name.trim() : "";
  if (name.length < 2 || name.length > 40) throw new StoreInputError("Category name must contain 2 to 40 characters.");
  return mutateSettings((store) => {
    if (store.categories.some((category) => category.name.toLocaleLowerCase() === name.toLocaleLowerCase())) {
      throw new StoreInputError("A category with that name already exists.");
    }
    const category: Category = {
      id: `category-${crypto.randomUUID()}`,
      name,
      sortOrder: Math.max(-1, ...store.categories.map((item) => item.sortOrder)) + 1,
    };
    store.categories.push(category);
    return { ok: true, category: { ...category, productCount: 0 } };
  });
}

export async function deleteCategory(categoryId: string) {
  return mutateSettings((store) => {
    const category = store.categories.find((item) => item.id === categoryId);
    if (!category) return null;
    const productIds = new Set(store.products.filter((product) => product.categoryId === categoryId).map((product) => product.id));
    store.products = store.products.filter((product) => !productIds.has(product.id));
    store.categories = store.categories.filter((item) => item.id !== categoryId);
    return { ok: true, deleted: categoryId, deletedProducts: productIds.size };
  });
}

export async function listTables() {
  const store = normalizedSettings(await readSettingsRecord());
  return store.tables.slice().sort((a, b) => a.number - b.number);
}

export async function createTable(number: number) {
  return mutateSettings((store) => {
    if (store.tables.some((table) => table.number === number)) throw new StoreInputError("That table number already exists.");
    const table: TableRecord = { number, active: true, createdAt: new Date().toISOString() };
    store.tables.push(table);
    return table;
  });
}

export async function setTableActive(number: number, active: boolean) {
  return mutateSettings((store) => {
    const table = store.tables.find((item) => item.number === number);
    if (!table) return null;
    table.active = active;
    return table;
  });
}

export async function getTable(number: number) {
  const store = normalizedSettings(await readSettingsRecord());
  return store.tables.find((table) => table.number === number) || null;
}

export async function getDishes() {
  const store = normalizedSettings(await readSettingsRecord());
  return { record: { dishes: store.dishes, dish: store.dishes[0] || null } };
}

export async function saveDishes(input: unknown) {
  if (!isRecord(input)) throw new StoreInputError("A dishes list is required.");
  const requested = Array.isArray(input.dishes)
    ? input.dishes
    : isRecord(input.dish)
      ? [input.dish]
      : input.dish === null
        ? []
        : null;
  if (!requested || requested.length > Object.keys(DAILY_DISHES).length) {
    throw new StoreInputError("Choose between zero and nine daily dishes.");
  }
  const seen = new Set<number>();
  const today = new Intl.DateTimeFormat("en-CA", { timeZone: "Africa/Algiers" }).format(new Date());
  const dishes = requested.map((item) => {
    if (!isRecord(item)) throw new StoreInputError("Invalid daily dish.");
    const id = item.id;
    const price = item.price;
    if (typeof id !== "number" || !Number.isInteger(id) || !DAILY_DISHES[id] || seen.has(id)) {
      throw new StoreInputError("Choose each valid dish only once.");
    }
    if (typeof price !== "number" || !Number.isSafeInteger(price) || price < 0 || price > 1_000_000_000) {
      throw new StoreInputError("Enter a valid price for every selected dish.");
    }
    seen.add(id);
    return { id, ...DAILY_DISHES[id], price, updated: today };
  });
  return mutateSettings((store) => {
    store.dishes = dishes;
    store.dish = dishes[0] || null;
    return { ok: true, record: { dishes, dish: dishes[0] || null } };
  });
}

export async function listOrders(limit = 100) {
  const root = await readOrdersRecord();
  const orders = Array.isArray(root.orders) ? root.orders as OrderRecord[] : [];
  return orders.slice().sort((a, b) => b.createdAt.localeCompare(a.createdAt)).slice(0, limit);
}

export async function saveOrder(order: OrderRecord) {
  return mutateOrders((root, orders) => {
    root.orders = [order, ...orders];
    return order;
  });
}

export async function updateOrder(id: string, status: unknown) {
  const valid = ["new", "confirmed", "preparing", "completed", "cancelled"];
  if (typeof status !== "string" || !valid.includes(status)) throw new StoreInputError("Choose a valid order status.");
  return mutateOrders((root, orders) => {
    const order = orders.find((item) => item.id === id);
    if (!order) return null;
    order.status = status as OrderRecord["status"];
    root.orders = orders;
    return order;
  });
}
