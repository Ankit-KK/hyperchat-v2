/**
 * Donor text is stored entity-encoded (backend payments/rules.py sanitize: & < > " ' as entities). Shown as plain
 * text only, never as HTML: React escapes it again. "&amp;" is decoded last, so "&amp;lt;" stays the text "&lt;".
 */
export const plain = (text: string) =>
  text
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#x27;/g, "'")
    .replace(/&amp;/g, "&");
