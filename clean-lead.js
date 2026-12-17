/**
 * ============================================================================
 *  n8n CODE NODE — GoHighLevel webhook  →  clean, flat lead records
 * ============================================================================
 *  Mode: "Run Once for All Items"  (the Code Node default).
 *  Input : one or more messy n8n items coming from a GHL webhook.
 *  Output: one clean n8n item per lead -> { json: { firstName, lastName, phone,
 *          email, ... } }, with every null / undefined / empty value removed.
 *          Each output item = one row ready for your database/HTTP node.
 *
 *  It copes with GHL's inconsistency:
 *    - body may be at the top level OR nested under `.body` (n8n Webhook node)
 *      OR inside a `contact` wrapper.
 *    - keys come in every flavour: "firstName", "first_name", "First Name".
 *    - only a `full_name` may be present (we split it).
 *    - custom fields arrive as an ARRAY [{id,name,value}] or an OBJECT {name:value}.
 *
 *  Bad leads (no email AND no phone) and per-item crashes are emitted as tagged
 *  { _error: true } items instead of killing the whole batch — route them with
 *  an IF node on `_error`.
 * ============================================================================
 */

// ---- helpers --------------------------------------------------------------

// True for the junk we want gone: null, undefined, ""/whitespace, [], {}.
const isEmpty = (v) =>
  v === null ||
  v === undefined ||
  (typeof v === 'string' && v.trim() === '') ||
  (Array.isArray(v) && v.length === 0) ||
  (typeof v === 'object' && !Array.isArray(v) && Object.keys(v).length === 0);

// Strip empty keys and trim strings -> a clean, flat object.
function clean(obj) {
  const out = {};
  for (const [k, v] of Object.entries(obj)) {
    if (isEmpty(v)) continue;
    out[k] = typeof v === 'string' ? v.trim() : v;
  }
  return out;
}

// Normalise an object's keys so casing/spaces/underscores stop mattering:
// "First Name", "first_name", "firstName"  ->  "firstname".
function normalizeKeys(obj) {
  const map = {};
  for (const key of Object.keys(obj || {})) {
    map[key.toLowerCase().replace(/[\s_\-]/g, '')] = obj[key];
  }
  return map;
}

// Return the first candidate key that holds a non-empty value.
function firstOf(map, candidates) {
  for (const c of candidates) {
    if (!isEmpty(map[c])) return map[c];
  }
  return undefined;
}

// Flatten GHL custom fields (array form OR object form) into { name: value }.
function flattenCustomFields(src) {
  const out = {};
  const cf = src.customFields || src.custom_fields || src.customData || src.custom_data;
  if (Array.isArray(cf)) {
    for (const f of cf) {
      const key = f && (f.name || f.key || f.id);
      if (!key) continue;
      out[String(key)] = Array.isArray(f.value) ? f.value.filter((x) => !isEmpty(x)) : f.value;
    }
  } else if (cf && typeof cf === 'object') {
    Object.assign(out, cf);
  }
  return out;
}

// ---- main loop ------------------------------------------------------------

const items = $input.all();
const results = [];

for (let i = 0; i < items.length; i++) {
  try {
    const root = items[i].json || {};

    // Unwrap: n8n's Webhook node nests the POST body under `.body`; GHL native
    // triggers post at the top level; some payloads wrap fields in `contact`.
    const src = root.body && typeof root.body === 'object' ? root.body : root;
    const contact = src.contact && typeof src.contact === 'object' ? src.contact : {};

    // Search both the contact wrapper and the top level (top level wins on clash).
    const map = normalizeKeys({ ...contact, ...src });

    // --- the four required fields ---
    let firstName = firstOf(map, ['firstname', 'first']);
    let lastName = firstOf(map, ['lastname', 'last', 'surname']);
    const phone = firstOf(map, ['phone', 'phonenumber', 'mobile', 'contactphone']);
    const email = firstOf(map, ['email', 'emailaddress', 'contactemail']);

    // Fallback: if first/last are missing but a full name exists, split it.
    const fullName = firstOf(map, ['fullname', 'name', 'contactname']);
    if ((isEmpty(firstName) || isEmpty(lastName)) && !isEmpty(fullName)) {
      const parts = String(fullName).trim().split(/\s+/);
      if (isEmpty(firstName)) firstName = parts.shift();
      if (isEmpty(lastName) && parts.length) lastName = parts.join(' ');
    }

    // Optional DB primary key.
    const contactId = firstOf(map, ['contactid', 'id']);

    // Core record. Coerce phone/id to strings (DB columns are usually text),
    // lower-case the email.
    const core = {
      contactId: isEmpty(contactId) ? undefined : String(contactId),
      firstName,
      lastName,
      phone: isEmpty(phone) ? undefined : String(phone).trim(),
      email: isEmpty(email) ? undefined : String(email).toLowerCase().trim(),
    };

    // Merge order: custom fields FIRST so the four core fields always win on a
    // name clash. Delete the spread below if your DB has a fixed schema and you
    // want ONLY the four core fields.
    const record = clean({
      ...flattenCustomFields(src),
      ...core,
    });

    // A lead we can't contact is useless downstream -> treat as an error.
    if (isEmpty(record.email) && isEmpty(record.phone)) {
      throw new Error('Lead has neither email nor phone');
    }

    results.push({ json: record });
  } catch (err) {
    // Keep the batch alive; surface the failure so you can branch on `_error`.
    results.push({
      json: {
        _error: true,
        message: err.message,
        itemIndex: i,
        original: items[i] ? items[i].json : null,
      },
    });
  }
}

return results;
