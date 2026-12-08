/** Next.js page search params, and the first value of one of them. */
export type Search = Promise<Record<string, string | string[] | undefined>>;
export const one = (value: string | string[] | undefined) => (Array.isArray(value) ? value[0] : value);
