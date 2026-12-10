/**
 * Shared helper for Budgets FY selects: add the next (or chosen) fiscal year.
 */
(function (global) {
  function nextYearFromOptions(options) {
    const years = (options || [])
      .map((value) => Number(value))
      .filter((value) => Number.isFinite(value));
    if (!years.length) return null;
    return Math.max(...years) + 1;
  }

  function syncAddYearButton(button, options) {
    if (!button) return;
    const next = nextYearFromOptions(options);
    if (next == null) {
      button.hidden = true;
      button.removeAttribute("data-next-year");
      return;
    }
    button.hidden = false;
    button.dataset.nextYear = String(next);
    button.textContent = `Add FY ${next}`;
  }

  function rebuildSelect(
    select,
    options,
    selectedValue,
    { includeAny = false, labelPrefix = "FY " } = {}
  ) {
    if (!select) return;
    const years = options || [];
    const parts = [];
    if (includeAny) {
      parts.push('<option value="any">Any</option>');
    }
    years.forEach((fy) => {
      parts.push(`<option value="${fy}">${labelPrefix}${fy}</option>`);
    });
    select.innerHTML = parts.join("");
    const wanted = selectedValue == null ? "" : String(selectedValue);
    if (wanted && [...select.options].some((opt) => opt.value === wanted)) {
      select.value = wanted;
    } else if (includeAny) {
      select.value = "any";
    } else if (years.length) {
      select.value = String(years[0]);
    }
  }

  async function addYear({
    button,
    selectIds = ["fiscal-year-select"],
    includeAny = false,
    labelPrefix = "FY ",
    fiscalYear = null,
    onAdded = null,
  } = {}) {
    const payload = {};
    if (fiscalYear != null) {
      payload.fiscal_year = Number(fiscalYear);
    }
    const res = await fetch("/api/benchmarking/fiscal-years", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const detail = data.detail;
      const message = Array.isArray(detail)
        ? detail.map((item) => item.msg || String(item)).join(", ")
        : detail || "Failed to add year";
      throw new Error(message);
    }
    const options = data.fiscal_year_options || [];
    const selected = data.fiscal_year != null ? String(data.fiscal_year) : null;
    selectIds.forEach((id) => {
      rebuildSelect(document.getElementById(id), options, selected, {
        includeAny,
        labelPrefix,
      });
    });
    syncAddYearButton(button, options);
    if (typeof onAdded === "function") {
      await onAdded(data);
    }
    return data;
  }

  global.ForecastFiscalYears = {
    nextYearFromOptions,
    syncAddYearButton,
    rebuildSelect,
    addYear,
  };
})(window);
