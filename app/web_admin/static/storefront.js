/* Persian RTL AI-Accounts Storefront Client — Enhanced Luxury UX */
(function () {
  "use strict";

  const state = {
    csrfToken: document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "",
    user: null,
    categories: [],
    products: [],
    cardMethods: [],
    maintenanceMode: false,
    botUsername: "",
    selectedCategoryId: null,
    searchQuery: "",
    activeTab: "shop",
    selectedProduct: null,
    selectedQty: 1,
    meData: null,
  };

  function toFaDigits(value) {
    return String(value).replace(/\d/g, (d) => "۰۱۲۳۴۵۶۷۸۹"[Number(d)]);
  }

  function toEnDigits(value) {
    return String(value || "")
      .replace(/[۰-۹]/g, (d) => String("۰۱۲۳۴۵۶۷۸۹".indexOf(d)))
      .replace(/[٠-٩]/g, (d) => String("٠١٢٣٤٥٦٧٨٩".indexOf(d)))
      .replace(/[^\d]/g, "");
  }

  function formatIrt(amount) {
    const num = Math.round(Number(amount || 0));
    if (!Number.isFinite(num)) return "۰ تومان";
    return toFaDigits(num.toLocaleString("en-US")) + " تومان";
  }

  function formatCardNumber(card) {
    const digits = String(card || "").replace(/\D/g, "");
    return digits.replace(/(\d{4})(?=\d)/g, "$1  ");
  }

  function formatDate(iso) {
    if (!iso) return "-";
    try {
      return new Intl.DateTimeFormat("fa-IR", {
        dateStyle: "short",
        timeStyle: "short",
      }).format(new Date(iso));
    } catch (_) {
      return iso;
    }
  }

  function resolveBrandEmblem(prod) {
    const text = `${prod.slug || ""} ${prod.title || ""}`.toLowerCase();
    if (text.includes("gemini")) return "✨";
    if (text.includes("chatgpt") || text.includes("gpt") || text.includes("openai")) return "🧠";
    if (text.includes("claude")) return "⚡";
    return prod.color_emoji || "🤖";
  }

  function showToast(message, type = "info") {
    const host = document.getElementById("toast-container");
    if (!host) return;
    const el = document.createElement("div");
    const colorCls =
      type === "error"
        ? "bg-red-950/95 border-red-500/60 text-red-100"
        : type === "success"
          ? "bg-emerald-950/95 border-emerald-500/60 text-emerald-100"
          : "bg-slate-900/95 border-blue-500/60 text-slate-100";
    el.className = `rounded-2xl border px-4 py-3 text-xs font-bold shadow-2xl backdrop-blur-md animate-in ${colorCls}`;
    el.textContent = message;
    host.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function apiFetch(url, options = {}) {
    const headers = new Headers(options.headers || {});
    const method = (options.method || "GET").toUpperCase();
    if (method !== "GET" && state.csrfToken) {
      headers.set("X-CSRF-Token", state.csrfToken);
    }
    const resp = await fetch(url, {
      ...options,
      method,
      headers,
      credentials: "same-origin",
    });
    const data = await resp.json().catch(() => ({}));
    if (data && data.csrf_token) {
      state.csrfToken = data.csrf_token;
    }
    if (!resp.ok || data.ok === false) {
      const msg = data.detail || data.message || `خطای درخواست (${resp.status})`;
      throw new Error(msg);
    }
    return data;
  }

  function switchTab(tabName) {
    state.activeTab = tabName;
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("hidden", panel.id !== `tab-${tabName}`);
    });
    document.querySelectorAll(".nav-tab-btn").forEach((btn) => {
      btn.classList.toggle("tab-btn-active", btn.dataset.tab === tabName);
    });
    document.querySelectorAll(".mobile-nav-btn").forEach((btn) => {
      btn.classList.toggle("mobile-nav-active", btn.dataset.tab === tabName);
    });
    window.scrollTo({ top: 0, behavior: "smooth" });
    if ((tabName === "orders" || tabName === "support" || tabName === "deposit") && state.user) {
      loadMeData();
    }
  }

  function openAuthModal(mode = "login") {
    const modal = document.getElementById("auth-modal");
    if (!modal) return;
    setAuthMode(mode);
    modal.classList.remove("hidden");
  }

  function closeAuthModal() {
    document.getElementById("auth-modal")?.classList.add("hidden");
  }

  function closePurchaseModal() {
    document.getElementById("purchase-modal")?.classList.add("hidden");
  }

  function setAuthMode(mode) {
    const isLogin = mode === "login";
    document.getElementById("auth-login-form")?.classList.toggle("hidden", !isLogin);
    document.getElementById("auth-register-form")?.classList.toggle("hidden", isLogin);
    const loginBtn = document.getElementById("auth-switch-login");
    const regBtn = document.getElementById("auth-switch-register");
    if (loginBtn && regBtn) {
      loginBtn.className = isLogin
        ? "py-2.5 rounded-xl bg-blue-600 text-white transition"
        : "py-2.5 rounded-xl text-slate-400 hover:text-white transition";
      regBtn.className = !isLogin
        ? "py-2.5 rounded-xl bg-emerald-500 text-slate-950 font-extrabold transition"
        : "py-2.5 rounded-xl text-slate-400 hover:text-white transition";
    }
  }

  function renderHeaderAuth() {
    const area = document.getElementById("header-auth-area");
    if (!area) return;
    area.innerHTML = "";
    if (!state.user) {
      const btn = document.createElement("button");
      btn.id = "open-auth-btn";
      btn.type = "button";
      btn.className = "btn-emerald";
      btn.textContent = "ورود / ثبت‌نام";
      btn.addEventListener("click", () => openAuthModal("login"));
      area.appendChild(btn);
    } else {
      const balBtn = document.createElement("button");
      balBtn.type = "button";
      balBtn.className =
        "px-3.5 py-2 rounded-xl bg-emerald-500/15 border border-emerald-400/35 text-emerald-300 text-xs font-extrabold hover:bg-emerald-500/25 transition";
      balBtn.textContent = `💰 ${formatIrt(state.user.balance_irt)}`;
      balBtn.addEventListener("click", () => switchTab("orders"));

      const userChip = document.createElement("span");
      userChip.className = "hidden lg:inline-flex items-center px-3 py-2 rounded-xl bg-slate-900/90 border border-slate-800 text-xs text-slate-300 max-w-[175px] truncate";
      userChip.textContent = state.user.full_name || state.user.email || "کاربر";

      const logoutBtn = document.createElement("button");
      logoutBtn.type = "button";
      logoutBtn.className =
        "px-3 py-2 rounded-xl bg-slate-900 hover:bg-red-950/60 border border-slate-700 hover:border-red-500/40 text-xs text-slate-300 hover:text-red-200 transition";
      logoutBtn.textContent = "خروج";
      logoutBtn.addEventListener("click", handleLogout);

      area.append(balBtn, userChip, logoutBtn);
    }

    const depWarn = document.getElementById("deposit-auth-warning");
    if (depWarn) depWarn.classList.toggle("hidden", Boolean(state.user));

    const ordWarn = document.getElementById("orders-auth-warning");
    const ordBody = document.getElementById("orders-authed-content");
    if (ordWarn && ordBody) {
      ordWarn.classList.toggle("hidden", Boolean(state.user));
      ordBody.classList.toggle("hidden", !state.user);
    }

    const supWarn = document.getElementById("support-auth-warning");
    const supBody = document.getElementById("support-authed-content");
    if (supWarn && supBody) {
      supWarn.classList.toggle("hidden", Boolean(state.user));
      supBody.classList.toggle("hidden", !state.user);
    }
  }

  function renderCategoryFilters() {
    const host = document.getElementById("category-filters");
    if (!host) return;
    host.innerHTML = "";

    const makePill = (id, label, colorHex) => {
      const btn = document.createElement("button");
      btn.type = "button";
      const isActive = state.selectedCategoryId === id;
      btn.className = isActive
        ? "px-4 py-2 rounded-2xl text-xs font-extrabold text-white border transition shadow-md"
        : "px-4 py-2 rounded-2xl text-xs font-bold bg-slate-900/80 hover:bg-slate-800 text-slate-300 border border-slate-800 transition";
      if (isActive) {
        const hex = colorHex || "#3b82f6";
        btn.style.backgroundColor = `${hex}30`;
        btn.style.borderColor = hex;
      }
      btn.textContent = label;
      btn.addEventListener("click", () => {
        state.selectedCategoryId = id;
        renderCategoryFilters();
        renderProductsGrid();
      });
      return btn;
    };

    host.appendChild(makePill(null, "✨ همه اشتراک‌ها", "#38bdf8"));
    state.categories.forEach((cat) => {
      host.appendChild(makePill(cat.id, `${cat.color_emoji || ""} ${cat.name}`.trim(), cat.color_hex));
    });
  }

  function computeEffectiveUnitIrt(product, qty) {
    let unit = Number(product.price_irt || 0);
    const tiers = (product.bulk_tiers || []).slice().sort((a, b) => a.min_qty - b.min_qty);
    for (const tier of tiers) {
      if (qty >= tier.min_qty && tier.unit_price_irt != null) {
        unit = Number(tier.unit_price_irt);
      }
    }
    return unit;
  }

  function getStockInfo(prod) {
    if (prod.delivery_type === "manual" && prod.manual_stock_count === -1) {
      return { text: "موجود • آماده فعال‌سازی", available: true, count: -1 };
    }
    const cnt = Number(prod.available_stock || 0);
    if (cnt <= 0) {
      return { text: "ناموجود", available: false, count: 0 };
    }
    return { text: `موجود: ${toFaDigits(cnt)} عدد`, available: true, count: cnt };
  }

  function renderProductsGrid() {
    const grid = document.getElementById("products-grid");
    if (!grid) return;
    grid.innerHTML = "";

    const q = state.searchQuery.trim().toLowerCase();
    const filtered = state.products.filter((p) => {
      if (state.selectedCategoryId !== null && p.category_id !== state.selectedCategoryId) return false;
      if (q && !`${p.title} ${p.description} ${p.slug}`.toLowerCase().includes(q)) return false;
      return true;
    });

    if (!filtered.length) {
      const empty = document.createElement("div");
      empty.className = "glass-card p-10 text-center text-sm text-slate-400 col-span-full";
      empty.textContent = "محصولی با این فیلتر پیدا نشد.";
      grid.appendChild(empty);
      return;
    }

    filtered.forEach((prod) => {
      const hex = /^#[0-9a-f]{6}$/i.test(prod.color_hex || "") ? prod.color_hex : "#3b82f6";
      const stock = getStockInfo(prod);
      const baseIrt = Number(prod.price_irt || 0);
      const sortedTiers = (prod.bulk_tiers || []).slice().sort((a, b) => a.min_qty - b.min_qty);
      let maxDiscountPct = 0;
      if (baseIrt > 0 && sortedTiers.length) {
        const minTierIrt = Math.min(...sortedTiers.map((t) => Number(t.unit_price_irt || baseIrt)));
        if (minTierIrt < baseIrt) {
          maxDiscountPct = Math.round(((baseIrt - minTierIrt) / baseIrt) * 100);
        }
      }

      const card = document.createElement("article");
      card.className = "product-card";
      card.style.setProperty("--accent", hex);

      const top = document.createElement("div");
      top.className = "space-y-3.5 relative z-10";

      const metaRow = document.createElement("div");
      metaRow.className = "flex flex-wrap items-center justify-between gap-2";

      const leftBadges = document.createElement("div");
      leftBadges.className = "flex flex-wrap items-center gap-1.5";
      if (prod.is_pinned) {
        const pin = document.createElement("span");
        pin.className = "pinned-ribbon";
        pin.textContent = "🔥 پیشنهاد ویژه";
        leftBadges.appendChild(pin);
      }
      if (maxDiscountPct > 0) {
        const disc = document.createElement("span");
        disc.className = "discount-badge";
        disc.textContent = `تا ${toFaDigits(maxDiscountPct)}٪ تخفیف عمده`;
        leftBadges.appendChild(disc);
      }

      const stockBadge = document.createElement("span");
      stockBadge.className = stock.available
        ? "inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-emerald-500/12 border border-emerald-400/30 text-emerald-300 text-[11px] font-bold"
        : "inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-red-500/12 border border-red-400/30 text-red-300 text-[11px] font-bold";
      if (stock.available) {
        const dot = document.createElement("span");
        dot.className = "w-1.5 h-1.5 rounded-full bg-emerald-400";
        stockBadge.appendChild(dot);
      }
      const stockTxt = document.createElement("span");
      stockTxt.textContent = stock.text;
      stockBadge.appendChild(stockTxt);

      metaRow.append(leftBadges, stockBadge);

      const headerRow = document.createElement("div");
      headerRow.className = "flex items-start gap-3";
      const iconBox = document.createElement("div");
      iconBox.className = "product-icon-box";
      iconBox.textContent = resolveBrandEmblem(prod);

      const titleCol = document.createElement("div");
      titleCol.className = "min-w-0 flex-1";
      const title = document.createElement("h3");
      title.className = "text-base sm:text-lg font-black text-white leading-snug";
      title.textContent = prod.title;
      const modeTag = document.createElement("div");
      modeTag.className = "text-[11px] text-slate-400 mt-0.5 font-semibold";
      modeTag.textContent = `${prod.color_emoji || "🟢"} ${prod.delivery_type === "auto" ? "تحویل خودکار آنی پس از پرداخت" : "فعال‌سازی اختصاصی روی اکانت شما"}`;
      titleCol.append(title, modeTag);
      headerRow.append(iconBox, titleCol);

      const desc = document.createElement("p");
      desc.className = "text-xs text-slate-300 leading-relaxed whitespace-pre-line line-clamp-3";
      desc.textContent = prod.description || "فعال‌سازی تضمینی همراه با پشتیبانی کامل در طول دوره اشتراک";

      top.append(metaRow, headerRow, desc);

      if (sortedTiers.length) {
        const tierGrid = document.createElement("div");
        tierGrid.className = "bulk-tier-grid";
        sortedTiers.forEach((tier) => {
          const cell = document.createElement("div");
          cell.className = "bulk-tier-cell";
          const qtyLbl = document.createElement("span");
          qtyLbl.className = "text-slate-400 font-bold";
          qtyLbl.textContent = `${toFaDigits(tier.min_qty)}+ عدد`;
          const prLbl = document.createElement("span");
          prLbl.className = "text-sky-300 font-extrabold";
          prLbl.textContent = formatIrt(tier.unit_price_irt);
          cell.append(qtyLbl, prLbl);
          tierGrid.appendChild(cell);
        });
        top.appendChild(tierGrid);
      }

      const bottom = document.createElement("div");
      bottom.className = "border-t border-slate-800/80 pt-4 space-y-3.5 relative z-10";

      const priceRow = document.createElement("div");
      priceRow.className = "flex items-end justify-between gap-2";

      const priceBox = document.createElement("div");
      const priceLabel = document.createElement("div");
      priceLabel.className = "text-[11px] text-slate-400";
      priceLabel.textContent = "قیمت تک‌عدد:";
      const priceVal = document.createElement("div");
      priceVal.className = "text-xl font-black text-emerald-400 tracking-tight";
      priceVal.textContent = formatIrt(prod.price_irt);
      priceBox.append(priceLabel, priceVal);

      const soldBadge = document.createElement("span");
      soldBadge.className = "text-[11px] px-2.5 py-1 rounded-xl bg-slate-900/90 border border-slate-800 text-slate-400 font-semibold";
      soldBadge.textContent = `فروش موفق: ${toFaDigits(prod.sold_count || 0)}`;
      priceRow.append(priceBox, soldBadge);

      const buyBtn = document.createElement("button");
      buyBtn.type = "button";
      buyBtn.disabled = !stock.available || state.maintenanceMode;
      buyBtn.className =
        stock.available && !state.maintenanceMode
          ? "w-full py-3 rounded-2xl text-white font-extrabold text-xs sm:text-sm transition shadow-lg hover:brightness-110 active:scale-[0.99]"
          : "w-full py-3 rounded-2xl bg-slate-800 text-slate-500 font-bold text-xs cursor-not-allowed";
      if (stock.available && !state.maintenanceMode) {
        buyBtn.style.background = `linear-gradient(135deg, ${hex}, #2563eb)`;
        buyBtn.style.boxShadow = `0 12px 26px -10px ${hex}`;
      }
      buyBtn.textContent = state.maintenanceMode
        ? "فروشگاه در حال بروزرسانی"
        : stock.available
          ? "انتخاب پلن و خرید ←"
          : "ناموجود";
      buyBtn.addEventListener("click", () => openPurchaseModal(prod));

      bottom.append(priceRow, buyBtn);
      card.append(top, bottom);
      grid.appendChild(card);
    });
  }

  function openPurchaseModal(prod) {
    state.selectedProduct = prod;
    state.selectedQty = 1;
    const modal = document.getElementById("purchase-modal");
    if (!modal) return;

    const hex = /^#[0-9a-f]{6}$/i.test(prod.color_hex || "") ? prod.color_hex : "#3b82f6";
    const badge = document.getElementById("modal-prod-badge");
    badge.style.backgroundColor = `${hex}22`;
    badge.style.border = `1px solid ${hex}66`;
    badge.style.color = "#f8fafc";
    badge.textContent = `${prod.color_emoji || "🟢"} ${prod.delivery_type === "auto" ? "تحویل خودکار فوری" : "فعال‌سازی توسط پشتیبانی"}`;

    document.getElementById("modal-prod-title").textContent = prod.title;
    document.getElementById("modal-prod-desc").textContent = prod.description || "";

    const rulesBox = document.getElementById("modal-rules-box");
    const rulesText = document.getElementById("modal-rules-text");
    if (prod.rules && prod.rules.trim()) {
      rulesText.textContent = prod.rules;
      rulesBox.classList.remove("hidden");
    } else {
      rulesBox.classList.add("hidden");
    }

    const bulkBox = document.getElementById("modal-bulk-box");
    const bulkTiers = document.getElementById("modal-bulk-tiers");
    bulkTiers.innerHTML = "";
    if (prod.bulk_tiers && prod.bulk_tiers.length) {
      prod.bulk_tiers.forEach((tier) => {
        const chip = document.createElement("span");
        chip.className = "px-2.5 py-1 rounded-xl bg-slate-900 border border-slate-700 text-[11px] text-sky-200 font-bold";
        chip.textContent = `${toFaDigits(tier.min_qty)}+ عدد ← ${formatIrt(tier.unit_price_irt)}`;
        bulkTiers.appendChild(chip);
      });
      bulkBox.classList.remove("hidden");
    } else {
      bulkBox.classList.add("hidden");
    }

    const chipsHost = document.getElementById("modal-qty-chips");
    chipsHost.innerHTML = "";
    const chipValues = [1, ...(prod.bulk_tiers || []).map((t) => t.min_qty)];
    const uniqueChips = [...new Set(chipValues)].sort((a, b) => a - b);
    uniqueChips.forEach((qVal) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.dataset.qtyChip = String(qVal);
      btn.className = "px-3 py-1.5 rounded-xl bg-slate-900 hover:bg-slate-800 border border-slate-700 text-[11px] font-bold text-slate-200 transition";
      btn.textContent = `${toFaDigits(qVal)} عدد`;
      btn.addEventListener("click", () => {
        state.selectedQty = qVal;
        document.getElementById("modal-qty-input").value = String(qVal);
        updateModalPriceSummary();
      });
      chipsHost.appendChild(btn);
    });

    const manualBox = document.getElementById("modal-manual-box");
    const manualPromptEl = document.getElementById("modal-manual-prompt");
    const guideLink = document.getElementById("modal-guide-link");
    const manualInput = document.getElementById("modal-fulfillment-input");
    manualInput.value = "";
    if (prod.delivery_type === "manual" && prod.requires_input) {
      manualBox.classList.remove("hidden");
      manualPromptEl.innerHTML = prod.manual_prompt_html || "لطفاً اطلاعات مورد نیاز برای فعال‌سازی محصول را وارد کنید.";
      if (prod.guide_url) {
        guideLink.href = prod.guide_url;
        guideLink.textContent = prod.guide_label || "📖 راهنما";
        guideLink.classList.remove("hidden");
      } else {
        guideLink.classList.add("hidden");
      }
    } else {
      manualBox.classList.add("hidden");
    }

    document.getElementById("modal-qty-input").value = "1";
    updateModalPriceSummary();
    modal.classList.remove("hidden");
  }

  function updateModalPriceSummary() {
    const prod = state.selectedProduct;
    if (!prod) return;
    const qty = Math.max(1, Math.min(1000, parseInt(state.selectedQty || 1, 10) || 1));
    state.selectedQty = qty;
    const baseIrt = Number(prod.price_irt || 0);
    const unitIrt = computeEffectiveUnitIrt(prod, qty);
    const totalIrt = unitIrt * qty;
    const totalSavings = Math.max(0, (baseIrt - unitIrt) * qty);

    document.getElementById("modal-unit-price").textContent = formatIrt(unitIrt);
    document.getElementById("modal-total-price").textContent = formatIrt(totalIrt);

    document.querySelectorAll("#modal-qty-chips button").forEach((btn) => {
      const chipVal = Number(btn.dataset.qtyChip || 0);
      btn.classList.toggle("quick-chip-active", chipVal === qty);
    });

    const savingsBadge = document.getElementById("modal-savings-badge");
    if (savingsBadge) {
      if (totalSavings > 0) {
        savingsBadge.textContent = `🎉 سود شما از تخفیف خرید عمده: ${formatIrt(totalSavings)}`;
        savingsBadge.classList.remove("hidden");
      } else {
        savingsBadge.classList.add("hidden");
      }
    }

    const shortfallBox = document.getElementById("modal-shortfall-box");
    const shortfallText = document.getElementById("modal-shortfall-text");
    const topupBtn = document.getElementById("modal-topup-btn");
    if (state.user) {
      const bal = Number(state.user.balance_irt || 0);
      if (bal < totalIrt) {
        const deficit = Math.ceil(totalIrt - bal);
        shortfallText.textContent = `موجودی فعلی شما ${formatIrt(bal)} است. برای تکمیل خرید حداقل ${formatIrt(deficit)} شارژ نیاز دارید.`;
        topupBtn.onclick = () => {
          closePurchaseModal();
          const depInput = document.getElementById("deposit-amount-input");
          depInput.value = String(deficit);
          updateDepositAmountPreview();
          switchTab("deposit");
        };
        shortfallBox.classList.remove("hidden");
      } else {
        shortfallBox.classList.add("hidden");
      }
    } else {
      shortfallBox.classList.add("hidden");
    }
  }

  function updateDepositAmountPreview() {
    const input = document.getElementById("deposit-amount-input");
    const preview = document.getElementById("deposit-amount-preview");
    if (!input || !preview) return;
    const clean = toEnDigits(input.value);
    if (!clean) {
      preview.textContent = "";
    } else {
      preview.textContent = `مبلغ واردشده: ${formatIrt(clean)}`;
    }
    document.querySelectorAll(".quick-irt-btn").forEach((btn) => {
      btn.classList.toggle("quick-chip-active", btn.dataset.quickIrt === clean);
    });
  }

  function renderCardMethods() {
    const list = document.getElementById("card-methods-list");
    const select = document.getElementById("deposit-method-select");
    if (!list || !select) return;
    list.innerHTML = "";
    select.innerHTML = "";

    if (!state.cardMethods.length) {
      const empty = document.createElement("div");
      empty.className = "text-xs text-amber-300";
      empty.textContent = "در حال حاضر کارت بانکی فعالی ثبت نشده است.";
      list.appendChild(empty);
      return;
    }

    state.cardMethods.forEach((m) => {
      const opt = document.createElement("option");
      opt.value = String(m.id);
      opt.textContent = `${m.title}${m.bank_name ? ` (${m.bank_name})` : ""}`;
      select.appendChild(opt);

      const box = document.createElement("div");
      box.className = "bank-card-visual space-y-4";

      const head = document.createElement("div");
      head.className = "flex items-center justify-between gap-2";
      const bankTitle = document.createElement("div");
      bankTitle.className = "text-sm font-black text-white";
      bankTitle.textContent = m.bank_name || m.title;
      const chip = document.createElement("div");
      chip.className = "emv-chip";
      head.append(bankTitle, chip);

      const digitsWrap = document.createElement("div");
      digitsWrap.className = "rounded-2xl bg-slate-950/55 border border-white/10 px-4 py-3 flex items-center justify-between gap-3";
      const numEl = document.createElement("span");
      numEl.className = "ltr-num bank-card-digits";
      numEl.textContent = formatCardNumber(m.card_number);

      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "px-3 py-1.5 rounded-xl bg-sky-500/25 hover:bg-sky-500/40 border border-sky-300/40 text-sky-100 text-[11px] font-extrabold shrink-0 transition";
      copyBtn.textContent = "کپی کارت";
      copyBtn.addEventListener("click", () => {
        navigator.clipboard?.writeText(String(m.card_number || "").replace(/\s+/g, ""));
        copyBtn.textContent = "✓ کپی شد";
        showToast("شماره کارت در حافظه کپی شد", "success");
        setTimeout(() => {
          copyBtn.textContent = "کپی کارت";
        }, 2000);
      });
      digitsWrap.append(numEl, copyBtn);

      const foot = document.createElement("div");
      foot.className = "flex flex-wrap items-center justify-between gap-2 text-xs";
      const holder = document.createElement("span");
      holder.className = "text-slate-100 font-bold";
      holder.textContent = `به نام: ${m.cardholder_name || "-"}`;
      const minBadge = document.createElement("span");
      minBadge.className = "text-[11px] px-2.5 py-0.5 rounded-full bg-slate-950/60 border border-white/15 text-sky-200";
      minBadge.textContent = `حداقل: ${formatIrt(m.min_deposit_irt)}`;
      foot.append(holder, minBadge);

      box.append(head, digitsWrap, foot);
      if (m.instructions) {
        const inst = document.createElement("div");
        inst.className = "text-[11px] text-sky-100/80 leading-relaxed whitespace-pre-line border-t border-white/10 pt-2.5";
        inst.textContent = m.instructions;
        box.appendChild(inst);
      }
      list.appendChild(box);
    });
  }

  function translateStatusBadge(status) {
    const map = {
      completed: ["تکمیل شده ✅", "bg-emerald-500/15 text-emerald-300 border-emerald-400/30"],
      pending_fulfillment: ["در حال فعال‌سازی ⏳", "bg-amber-500/15 text-amber-300 border-amber-400/30"],
      pending_input: ["نیازمند ثبت اطلاعات 📝", "bg-blue-500/15 text-blue-300 border-blue-400/30"],
      cancelled: ["لغو شده", "bg-slate-800 text-slate-400 border-slate-700"],
      refunded: ["بازگشت وجه 💸", "bg-purple-500/15 text-purple-300 border-purple-400/30"],
      pending: ["در انتظار تایید ادمین ⏳", "bg-amber-500/15 text-amber-300 border-amber-400/30"],
      approved: ["تایید و شارژ شد ✅", "bg-emerald-500/15 text-emerald-300 border-emerald-400/30"],
      rejected: ["رد شده ❌", "bg-red-500/15 text-red-300 border-red-400/30"],
      open: ["باز 🟢", "bg-emerald-500/15 text-emerald-300 border-emerald-400/30"],
      answered: ["پاسخ داده شده 💬", "bg-sky-500/15 text-sky-300 border-sky-400/30"],
      closed: ["بسته شده 🔒", "bg-slate-800 text-slate-400 border-slate-700"],
    };
    const [label, cls] = map[status] || [status, "bg-slate-800 text-slate-300 border-slate-700"];
    const span = document.createElement("span");
    span.className = `px-2.5 py-1 rounded-full border text-[11px] font-bold ${cls}`;
    span.textContent = label;
    return span;
  }

  function renderMeSections() {
    const data = state.meData;
    if (!data || !data.user) return;
    state.user = data.user;
    renderHeaderAuth();

    document.getElementById("wallet-balance-irt").textContent = formatIrt(data.user.balance_irt);
    document.getElementById("profile-email-display").textContent = data.user.email || "";
    const tgStatus = document.getElementById("profile-tg-status");
    if (data.user.telegram_linked) {
      tgStatus.className = "text-emerald-300 font-bold";
      tgStatus.textContent = `✅ متصل به تلگرام (${data.user.username ? "@" + data.user.username : data.user.telegram_id})`;
    } else {
      tgStatus.className = "text-slate-400";
      tgStatus.textContent = "تلگرام هنوز متصل نشده است";
    }

    const depHost = document.getElementById("user-deposits-list");
    depHost.innerHTML = "";
    if (!data.payments.length) {
      depHost.textContent = "هنوز واریزی ثبت نکرده‌اید.";
    } else {
      data.payments.forEach((p) => {
        const row = document.createElement("div");
        row.className = "inset-panel p-4 flex flex-wrap items-center justify-between gap-3";
        const info = document.createElement("div");
        info.className = "space-y-1";
        const title = document.createElement("div");
        title.className = "font-bold text-slate-100";
        title.textContent = `واریز #${toFaDigits(p.id)} — ${formatIrt(p.amount_irt)}`;
        const meta = document.createElement("div");
        meta.className = "text-[11px] text-slate-400";
        meta.textContent = `کد پیگیری: ${p.authority_track_id || "-"} • ${formatDate(p.created_at)}`;
        info.append(title, meta);
        if (p.admin_note) {
          const note = document.createElement("div");
          note.className = "text-[11px] text-sky-300";
          note.textContent = `یادداشت ادمین: ${p.admin_note}`;
          info.appendChild(note);
        }
        row.append(info, translateStatusBadge(p.status));
        depHost.appendChild(row);
      });
    }

    const ordersHost = document.getElementById("user-orders-list");
    ordersHost.innerHTML = "";
    if (!data.orders.length) {
      const empty = document.createElement("div");
      empty.className = "text-xs text-slate-400";
      empty.textContent = "هنوز سفارشی ثبت نکرده‌اید.";
      ordersHost.appendChild(empty);
    } else {
      const prodById = Object.fromEntries(state.products.map((pr) => [pr.id, pr]));
      data.orders.forEach((o) => {
        const prod = prodById[o.product_id];
        const card = document.createElement("div");
        card.className = "inset-panel p-4 space-y-3";

        const head = document.createElement("div");
        head.className = "flex flex-wrap items-center justify-between gap-2";
        const titleBox = document.createElement("div");
        const title = document.createElement("div");
        title.className = "text-sm font-extrabold text-white";
        title.textContent = `${prod ? prod.title : `محصول #${o.product_id}`} × ${toFaDigits(o.quantity)}`;
        const sub = document.createElement("div");
        sub.className = "text-[11px] text-slate-400 mt-0.5 ltr-num font-mono";
        sub.textContent = `${o.order_number} • ${formatIrt(o.total_amount)} • ${formatDate(o.created_at)}`;
        titleBox.append(title, sub);
        head.append(titleBox, translateStatusBadge(o.status));
        card.appendChild(head);

        if (o.items && o.items.length) {
          const credWrap = document.createElement("div");
          credWrap.className = "space-y-2 pt-2 border-t border-slate-800/70";
          o.items.forEach((item, idx) => {
            if (!item.decrypted_payload) return;
            const itemWrap = document.createElement("div");
            itemWrap.className = "rounded-xl bg-emerald-950/40 border border-emerald-500/35 p-3 space-y-2";
            const itemRow = document.createElement("div");
            itemRow.className = "flex flex-wrap items-start justify-between gap-2";
            const rawPayload = String(item.decrypted_payload || "").trim();
            const firstLine = rawPayload.split("\n")[0].replace(/^#\d+\s+/, "").trim();
            const segs = firstLine.includes("|") ? firstLine.split("|").map((s) => s.trim()).filter(Boolean) : [];
            const emailPart = segs.find((s) => /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(s));
            const urlPart = segs.find((s) => /^https?:\/\//i.test(s));
            const passPart = segs.length >= 3 ? segs.find((s) => s !== emailPart && s !== urlPart) : null;

            let contentEl;
            if (emailPart && urlPart) {
              contentEl = document.createElement("div");
              contentEl.className = "space-y-1.5 text-xs flex-1 min-w-[200px]";
              const emLine = document.createElement("div");
              emLine.innerHTML = `<span class="text-slate-300 font-bold">📧 ایمیل شما:</span> `;
              const emCode = document.createElement("code");
              emCode.className = "ltr-num font-mono text-emerald-200 select-all break-all";
              emCode.textContent = emailPart;
              emLine.appendChild(emCode);
              contentEl.appendChild(emLine);
              if (passPart) {
                const pwLine = document.createElement("div");
                pwLine.innerHTML = `<span class="text-slate-300 font-bold">🔑 رمز عبور:</span> `;
                const pwCode = document.createElement("code");
                pwCode.className = "ltr-num font-mono text-emerald-200 select-all break-all";
                pwCode.textContent = passPart;
                pwLine.appendChild(pwCode);
                contentEl.appendChild(pwLine);
              }
              const siteLine = document.createElement("div");
              siteLine.innerHTML = `<span class="text-slate-300 font-bold">🌐 سایت برای دریافت کد:</span> `;
              const siteA = document.createElement("a");
              siteA.href = urlPart;
              siteA.target = "_blank";
              siteA.rel = "noopener noreferrer";
              siteA.className = "ltr-num font-mono text-sky-300 underline break-all";
              siteA.textContent = urlPart;
              siteLine.appendChild(siteA);
              contentEl.appendChild(siteLine);
            } else {
              contentEl = document.createElement("pre");
              contentEl.className = "text-xs font-mono text-emerald-200 whitespace-pre-wrap break-all ltr-num m-0 flex-1";
              contentEl.textContent = rawPayload;
            }
            const actions = document.createElement("div");
            actions.className = "flex items-center gap-1.5 shrink-0";
            const copyBtn = document.createElement("button");
            copyBtn.type = "button";
            copyBtn.className = "px-2.5 py-1 rounded-lg bg-emerald-500/20 hover:bg-emerald-500/35 text-emerald-200 text-[11px] font-bold";
            copyBtn.textContent = emailPart ? "کپی ایمیل" : `کپی #${toFaDigits(idx + 1)}`;
            copyBtn.addEventListener("click", () => {
              navigator.clipboard?.writeText(emailPart || rawPayload);
              showToast(emailPart ? "ایمیل کپی شد" : "اطلاعات اکانت کپی شد", "success");
            });
            actions.appendChild(copyBtn);

            const hasInboxUrl = /https?:\/\//i.test(item.decrypted_payload);
            const codeBox = document.createElement("div");
            codeBox.className = "hidden rounded-lg bg-slate-950/75 border border-sky-500/35 px-3 py-2 text-xs text-sky-100 flex flex-wrap items-center justify-between gap-2";
            if (hasInboxUrl) {
              const codeBtn = document.createElement("button");
              codeBtn.type = "button";
              codeBtn.className = "px-2.5 py-1 rounded-lg bg-sky-500/25 hover:bg-sky-500/40 text-sky-100 text-[11px] font-bold";
              codeBtn.textContent = "📩 دریافت کد تأیید";
              codeBtn.addEventListener("click", async () => {
                codeBtn.disabled = true;
                codeBtn.textContent = "⏳ در حال بررسی...";
                try {
                  const res = await apiFetch(`/store/api/orders/${o.id}/code`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ item_index: idx }),
                  });
                  codeBox.innerHTML = "";
                  codeBox.classList.remove("hidden");
                  if (res.found) {
                    const txt = document.createElement("span");
                    txt.className = "font-bold text-emerald-300 ltr-num";
                    txt.textContent = res.code ? `کد تأیید: ${res.code}` : res.raw_preview;
                    const cp = document.createElement("button");
                    cp.type = "button";
                    cp.className = "px-2 py-0.5 rounded bg-emerald-500/25 text-emerald-200 text-[11px] font-bold";
                    cp.textContent = "کپی کد";
                    cp.addEventListener("click", () => {
                      navigator.clipboard?.writeText(res.code || res.raw_preview || "");
                      showToast("کد تأیید کپی شد", "success");
                    });
                    codeBox.append(txt, cp);
                    showToast("کد تأیید دریافت شد!", "success");
                  } else {
                    const txt = document.createElement("span");
                    txt.className = "text-amber-200";
                    txt.textContent = "هنوز کدی دریافت نشده است. ابتدا ایمیل را در muse.ai وارد کنید (یا Resend بزنید) و ۵ ثانیه بعد دوباره روی «دریافت کد تأیید» کلیک کنید.";
                    codeBox.appendChild(txt);
                  }
                } catch (err) {
                  showToast(err.message || "خطا در دریافت کد", "error");
                } finally {
                  codeBtn.disabled = false;
                  codeBtn.textContent = "📩 دریافت کد تأیید";
                }
              });
              actions.appendChild(codeBtn);
            }

            itemRow.append(contentEl, actions);
            itemWrap.append(itemRow, codeBox);
            credWrap.appendChild(itemWrap);
          });
          card.appendChild(credWrap);
        }

        if (o.fulfillment_input) {
          const inp = document.createElement("div");
          inp.className = "rounded-xl bg-slate-900 border border-slate-800 p-3 text-xs text-slate-300";
          inp.textContent = `اطلاعات ارسالی شما: ${o.fulfillment_input}`;
          card.appendChild(inp);
        }

        if (o.fulfillment_note) {
          const note = document.createElement("div");
          note.className = "rounded-xl bg-blue-950/35 border border-blue-500/30 p-3 text-xs text-blue-100 whitespace-pre-line";
          note.textContent = `پاسخ / جزئیات تحویل پشتیبانی:\n${o.fulfillment_note}`;
          card.appendChild(note);
        }

        if (o.status === "pending_input") {
          const form = document.createElement("form");
          form.className = "flex gap-2 pt-2";
          const input = document.createElement("input");
          input.type = "text";
          input.required = true;
          input.placeholder = "اطلاعات فعال‌سازی را وارد کنید...";
          input.className = "field-input flex-1";
          const btn = document.createElement("button");
          btn.type = "submit";
          btn.className = "btn-primary py-2 px-4";
          btn.textContent = "ارسال";
          form.append(input, btn);
          form.addEventListener("submit", async (e) => {
            e.preventDefault();
            try {
              await apiFetch(`/store/api/orders/${o.id}/input`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ fulfillment_input: input.value.trim() }),
              });
              showToast("اطلاعات سفارش ارسال شد", "success");
              await loadMeData();
            } catch (err) {
              showToast(err.message, "error");
            }
          });
          card.appendChild(form);
        }

        ordersHost.appendChild(card);
      });
    }

    const ledgerHost = document.getElementById("user-ledger-list");
    ledgerHost.innerHTML = "";
    if (!data.wallet_ledger.length) {
      ledgerHost.textContent = "هنوز تراکنشی ثبت نشده است.";
    } else {
      data.wallet_ledger.forEach((entry) => {
        const row = document.createElement("div");
        row.className = "inset-panel px-3.5 py-2.5 flex items-center justify-between gap-2";
        const left = document.createElement("span");
        left.className = "text-slate-300";
        left.textContent = `${entry.reference_type} ${entry.note ? `(${entry.note})` : ""} • ${formatDate(entry.created_at)}`;
        const right = document.createElement("span");
        const delta = Number(entry.change_amount);
        right.className = delta >= 0 ? "font-bold text-emerald-400" : "font-bold text-rose-400";
        right.textContent = `${delta >= 0 ? "+" : "-"}${formatIrt(Math.abs(delta))}`;
        row.append(left, right);
        ledgerHost.appendChild(row);
      });
    }

    const tHost = document.getElementById("user-tickets-list");
    tHost.innerHTML = "";
    if (!data.tickets.length) {
      const empty = document.createElement("div");
      empty.className = "text-xs text-slate-400";
      empty.textContent = "شما هنوز تیکتی ثبت نکرده‌اید.";
      tHost.appendChild(empty);
    } else {
      data.tickets.forEach((t) => {
        const card = document.createElement("div");
        card.className = "inset-panel p-4 space-y-3";

        const head = document.createElement("div");
        head.className = "flex items-center justify-between gap-2";
        const title = document.createElement("div");
        title.className = "text-xs font-extrabold text-white";
        title.textContent = `${t.ticket_number}${t.subject ? ` — ${t.subject}` : ""}`;
        head.append(title, translateStatusBadge(t.status));
        card.appendChild(head);

        const msgsBox = document.createElement("div");
        msgsBox.className = "space-y-2 max-h-60 overflow-y-auto";
        (t.messages || []).forEach((m) => {
          const isAdmin = m.sender_role === "admin";
          const bubble = document.createElement("div");
          bubble.className = isAdmin
            ? "rounded-xl bg-blue-950/55 border border-blue-500/35 px-3 py-2 text-xs text-blue-100"
            : "rounded-xl bg-slate-900 border border-slate-800 px-3 py-2 text-xs text-slate-200";
          const sender = document.createElement("div");
          sender.className = "text-[10px] font-bold opacity-75 mb-0.5";
          sender.textContent = `${isAdmin ? "پشتیبانی" : "شما"} • ${formatDate(m.created_at)}`;
          const body = document.createElement("div");
          body.className = "whitespace-pre-wrap leading-relaxed";
          body.textContent = m.message_text || "[فایل ضمیمه]";
          bubble.append(sender, body);
          msgsBox.appendChild(bubble);
        });
        card.appendChild(msgsBox);

        if (t.status !== "closed") {
          const replyForm = document.createElement("form");
          replyForm.className = "flex gap-2 pt-1";
          const inp = document.createElement("input");
          inp.type = "text";
          inp.required = true;
          inp.placeholder = "پاسخ خود را بنویسید...";
          inp.className = "field-input flex-1";
          const btn = document.createElement("button");
          btn.type = "submit";
          btn.className = "btn-primary py-2 px-4";
          btn.textContent = "ارسال پاسخ";
          replyForm.append(inp, btn);
          replyForm.addEventListener("submit", async (e) => {
            e.preventDefault();
            try {
              await apiFetch(`/store/api/tickets/${t.id}/reply`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ message_text: inp.value.trim() }),
              });
              inp.value = "";
              showToast("پاسخ شما ارسال شد", "success");
              await loadMeData();
            } catch (err) {
              showToast(err.message, "error");
            }
          });
          card.appendChild(replyForm);
        }
        tHost.appendChild(card);
      });
    }
  }

  function updateReceiptPreview(file) {
    const box = document.getElementById("receipt-preview-box");
    const img = document.getElementById("receipt-preview-img");
    const nameEl = document.getElementById("receipt-preview-name");
    if (!box || !img || !nameEl) return;
    if (!file) {
      box.classList.add("hidden");
      img.removeAttribute("src");
      nameEl.textContent = "";
      return;
    }
    const sizeKb = Math.max(1, Math.round(file.size / 1024));
    nameEl.textContent = `${file.name} (${toFaDigits(sizeKb)} کیلوبایت)`;
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === "string") {
        img.src = reader.result;
      }
      box.classList.remove("hidden");
    };
    reader.readAsDataURL(file);
  }

  async function loadBootstrap() {
    try {
      const data = await apiFetch("/store/api/bootstrap");
      state.user = data.user || null;
      state.categories = data.categories || [];
      state.products = data.products || [];
      state.cardMethods = data.card_methods || [];
      state.maintenanceMode = Boolean(data.maintenance_mode);
      state.botUsername = data.bot_username || "";

      document.getElementById("maintenance-banner")?.classList.toggle("hidden", !state.maintenanceMode);
      renderHeaderAuth();
      renderCategoryFilters();
      renderProductsGrid();
      renderCardMethods();
      if (state.user) {
        await loadMeData();
      }
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function loadMeData() {
    if (!state.user) return;
    try {
      const data = await apiFetch("/store/api/me");
      state.meData = data;
      renderMeSections();
    } catch (err) {
      if (err.message.includes("401") || err.message.toLowerCase().includes("authentication")) {
        state.user = null;
        renderHeaderAuth();
      } else {
        showToast(err.message, "error");
      }
    }
  }

  async function handleLogout() {
    try {
      await apiFetch("/store/api/auth/logout", { method: "POST" });
      state.user = null;
      state.meData = null;
      renderHeaderAuth();
      showToast("با موفقیت از حساب خارج شدید", "info");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function wireEvents() {
    document.querySelectorAll(".nav-tab-btn, .mobile-nav-btn, .nav-tab-jump").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });
    document.getElementById("brand-home-btn")?.addEventListener("click", () => switchTab("shop"));
    document.getElementById("open-auth-btn")?.addEventListener("click", () => openAuthModal("login"));
    document.querySelectorAll(".open-auth-trigger").forEach((btn) => {
      btn.addEventListener("click", () => openAuthModal("login"));
    });
    document.getElementById("close-auth-modal")?.addEventListener("click", closeAuthModal);
    document.getElementById("close-purchase-modal")?.addEventListener("click", closePurchaseModal);
    document.getElementById("auth-switch-login")?.addEventListener("click", () => setAuthMode("login"));
    document.getElementById("auth-switch-register")?.addEventListener("click", () => setAuthMode("register"));

    // Backdrop click & Escape key to close modals cleanly
    document.getElementById("purchase-modal")?.addEventListener("click", (e) => {
      if (e.target.id === "purchase-modal") closePurchaseModal();
    });
    document.getElementById("auth-modal")?.addEventListener("click", (e) => {
      if (e.target.id === "auth-modal") closeAuthModal();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        closePurchaseModal();
        closeAuthModal();
      }
    });

    document.getElementById("catalog-search")?.addEventListener("input", (e) => {
      state.searchQuery = e.target.value || "";
      renderProductsGrid();
    });

    document.getElementById("qty-dec-btn")?.addEventListener("click", () => {
      state.selectedQty = Math.max(1, (state.selectedQty || 1) - 1);
      document.getElementById("modal-qty-input").value = String(state.selectedQty);
      updateModalPriceSummary();
    });
    document.getElementById("qty-inc-btn")?.addEventListener("click", () => {
      state.selectedQty = Math.min(1000, (state.selectedQty || 1) + 1);
      document.getElementById("modal-qty-input").value = String(state.selectedQty);
      updateModalPriceSummary();
    });
    document.getElementById("modal-qty-input")?.addEventListener("input", (e) => {
      state.selectedQty = e.target.value;
      updateModalPriceSummary();
    });

    document.getElementById("confirm-purchase-btn")?.addEventListener("click", async () => {
      if (!state.user) {
        openAuthModal("login");
        showToast("لطفاً ابتدا وارد حساب کاربری خود شوید", "info");
        return;
      }
      const prod = state.selectedProduct;
      if (!prod) return;
      const fulfillmentInput = document.getElementById("modal-fulfillment-input").value.trim();
      const btn = document.getElementById("confirm-purchase-btn");
      btn.disabled = true;
      try {
        const res = await apiFetch("/store/api/purchase", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            product_id: prod.id,
            quantity: Number(state.selectedQty || 1),
            fulfillment_input: fulfillmentInput || null,
          }),
        });
        state.user = res.user;
        closePurchaseModal();
        showToast(`سفارش ${res.order.order_number} با موفقیت ثبت شد!`, "success");
        await loadBootstrap();
        switchTab("orders");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("auth-login-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await apiFetch("/store/api/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            email: document.getElementById("login-email").value.trim(),
            password: document.getElementById("login-password").value,
          }),
        });
        state.user = res.user;
        closeAuthModal();
        showToast("ورود با موفقیت انجام شد", "success");
        renderHeaderAuth();
        await loadMeData();
        updateModalPriceSummary();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("auth-register-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await apiFetch("/store/api/auth/register", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            full_name: document.getElementById("reg-fullname").value.trim(),
            email: document.getElementById("reg-email").value.trim(),
            password: document.getElementById("reg-password").value,
          }),
        });
        state.user = res.user;
        closeAuthModal();
        showToast("حساب کاربری شما با موفقیت ساخته شد", "success");
        renderHeaderAuth();
        await loadMeData();
        updateModalPriceSummary();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Deposit amount live preview + quick chips
    const depInput = document.getElementById("deposit-amount-input");
    depInput?.addEventListener("input", updateDepositAmountPreview);
    document.querySelectorAll(".quick-irt-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (depInput) {
          depInput.value = btn.dataset.quickIrt || "";
          updateDepositAmountPreview();
        }
      });
    });

    // Receipt drag & drop + preview
    const dropzone = document.getElementById("deposit-dropzone");
    const fileInput = document.getElementById("deposit-file-input");
    dropzone?.addEventListener("click", () => fileInput?.click());
    dropzone?.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("is-dragover");
    });
    dropzone?.addEventListener("dragleave", () => dropzone.classList.remove("is-dragover"));
    dropzone?.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("is-dragover");
      const files = e.dataTransfer?.files;
      if (files && files.length && fileInput) {
        fileInput.files = files;
        updateReceiptPreview(files[0]);
      }
    });
    fileInput?.addEventListener("change", () => {
      updateReceiptPreview(fileInput.files?.[0] || null);
    });
    document.getElementById("receipt-clear-btn")?.addEventListener("click", () => {
      if (fileInput) fileInput.value = "";
      updateReceiptPreview(null);
    });

    document.getElementById("card-deposit-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.user) {
        openAuthModal("login");
        return;
      }
      const submitBtn = document.getElementById("deposit-submit-btn");
      submitBtn.disabled = true;
      try {
        const formData = new FormData(e.target);
        const res = await apiFetch("/store/api/deposits/card", {
          method: "POST",
          body: formData,
        });
        e.target.reset();
        updateDepositAmountPreview();
        updateReceiptPreview(null);
        showToast(`فیش #${res.payment.id} ثبت شد و جهت تایید برای ادمین ارسال گردید`, "success");
        await loadMeData();
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        submitBtn.disabled = false;
      }
    });

    document.getElementById("telegram-link-btn")?.addEventListener("click", async () => {
      if (!state.user) return openAuthModal("login");
      try {
        const res = await apiFetch("/store/api/telegram-link", { method: "POST" });
        const anchor = document.getElementById("telegram-link-anchor");
        anchor.href = res.url;
        anchor.classList.remove("hidden");
        showToast("لینک یکبارمصرف ساخته شد. روی دکمه سبز کلیک کنید و در تلگرام Start بزنید.", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.getElementById("refresh-me-btn")?.addEventListener("click", loadMeData);

    document.getElementById("support-ticket-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.user) return openAuthModal("login");
      try {
        await apiFetch("/store/api/tickets", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            category: document.getElementById("ticket-category-select").value,
            subject: document.getElementById("ticket-subject-input").value.trim(),
            message_text: document.getElementById("ticket-message-input").value.trim(),
          }),
        });
        document.getElementById("ticket-subject-input").value = "";
        document.getElementById("ticket-message-input").value = "";
        showToast("تیکت شما ثبت و برای پشتیبانی ارسال شد", "success");
        await loadMeData();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    wireEvents();
    loadBootstrap();
  });
})();
