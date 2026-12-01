export const OTHER = "__other__";
export type ChoiceAnswer = { selected: string[]; other_text: string; other_texts?: string[] };
export const isStructuredChoice = (field: any) => ["SINGLE_SELECT", "MULTI_SELECT"].includes(field.field_type) && !!field.config?.option_items?.length;
export const choiceAnswer = (value: unknown): ChoiceAnswer => value && typeof value === "object" && Array.isArray((value as ChoiceAnswer).selected)
  ? { selected: (value as ChoiceAnswer).selected, other_text: String((value as ChoiceAnswer).other_text || ""), ...(Array.isArray((value as ChoiceAnswer).other_texts) ? {other_texts:(value as ChoiceAnswer).other_texts}: {}) }
  : { selected: [], other_text: "" };
export const choiceText = (field: any, value: unknown) => {
  if (value == null || value === "") return "";
  if (field.field_type === "BOOLEAN") return value === true ? "Да" : value === false ? "Нет" : String(value);
  if (field.field_type === "DATE" && typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value)) return value.split("-").reverse().join(".");
  if (!isStructuredChoice(field)) return String(value ?? "");
  if (typeof value !== "object") return (field.config.option_items || []).find((item: any) => item.key === String(value))?.label || String(value);
  const answer = choiceAnswer(value);
  const labels = Object.fromEntries((field.config.option_items || []).map((item: any) => [item.key, item.label]));
  return answer.selected.flatMap(key => key === OTHER ? choiceOtherValues(answer).map(text=>text.trim()).filter(Boolean) : [labels[key] ?? key]).filter(Boolean).join(", ");
};
export const choiceOtherValues = (answer: ChoiceAnswer) => answer.other_texts ?? [answer.other_text];
export const choiceComplete = (field: any, value: unknown) => {
  const answer = choiceAnswer(value);
  return answer.selected.length > 0 && (!answer.selected.includes(OTHER) || !field.config?.other_required || choiceOtherValues(answer).some(text=>!!text.trim()));
};
