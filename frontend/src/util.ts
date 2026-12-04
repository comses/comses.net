type ExtractedAttributes = {
  [key: string]: any;
};

export function extractDataParams(elementId: string, names: string[]): ExtractedAttributes {
  /**
   * Extract parameters from data attributes
   *
   * @param elementId The id of the element
   * @param names The names of the attributes to extract and return (camelCase)
   */
  const el = document.getElementById(elementId);
  if (el) {
    const attributes = names.reduce<ExtractedAttributes>((acc: any, name) => {
      const hyphenatedName = name.replace(/[A-Z]/g, letter => `-${letter.toLowerCase()}`);
      const attrValue = el.getAttribute(`data-${hyphenatedName}`);

      if (attrValue) {
        try {
          const parsedValue = JSON.parse(attrValue);
          acc[name] = parsedValue;
        } catch {
          if (attrValue === "False") {
            acc[name] = false;
          } else if (attrValue === "True") {
            acc[name] = true;
          } else {
            acc[name] = attrValue;
          }
        }
      }
      return acc;
    }, {});
    return attributes;
  } else {
    return {};
  }
}

export function parseDates(data: any, keys: string[]) {
  /**
   * Parse dates (with Date.parse) in data object
   * @param data The data object to parse
   * @param keys The keys of the data object to parse
   * @returns The data object with parsed dates
   */
  for (const key of keys) {
    const parsedDate = Date.parse(data[key]);
    if (!isNaN(parsedDate)) {
      data[key] = new Date(parsedDate);
    }
  }
}

/** A short date like "Mar 4, 2026", omitting the year when it is this year */
export function formatDate(date: string | null | undefined, fallback = "Never") {
  if (!date) return fallback;
  const value = new Date(date);
  return value.toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    year: value.getFullYear() === new Date().getFullYear() ? undefined : "numeric",
  });
}

/** Whole days since a date, like "Today", "1 day" or "12 days" */
export function daysSince(date: string) {
  const days = Math.max(0, Math.floor((Date.now() - new Date(date).getTime()) / 86_400_000));
  if (days === 0) return "Today";
  return days === 1 ? "1 day" : `${days} days`;
}
