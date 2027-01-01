import 'server-only';

import { cache } from 'react';

import { branchesApi, cmsApi, deliveryApi } from '@/lib/api-server';
import type { BusinessDetails } from '@/lib/schema';

/**
 * The facts about the shop that the shop can change, read once per render.
 *
 * **The phone number is the one on the contact page**, which is edited in the
 * console (Content, Contact). Another number used to be typed into the
 * footer, the FAQ button, the structured data and both `llms*.txt` files, so a
 * change on the contact page reached the contact page and nowhere else, and
 * the site gave two answers to "what is your WhatsApp".
 */

/** What the contact page said when this was written, for when the CMS is down. */
const FALLBACK = {
  phone: '+971 55 554 3052',
  whatsapp: 'https://wa.me/971555543052',
  email: 'fatema_f@hotmail.co.uk',
};

export const getContact = cache(async (): Promise<typeof FALLBACK> => {
  try {
    // English on purpose: a number and an address are not translated, and the
    // two locales' copies of them have disagreed before.
    const { content } = await cmsApi.getPage('contact', 'en');
    const info = (content as { info?: Partial<typeof FALLBACK> }).info ?? {};
    return {
      phone: info.phone || FALLBACK.phone,
      whatsapp: info.whatsapp || FALLBACK.whatsapp,
      email: info.email || FALLBACK.email,
    };
  } catch {
    return FALLBACK;
  }
});

/** Never throws: each part falls back to saying nothing. */
export const getBusinessDetails = cache(async (): Promise<BusinessDetails> => {
  const [contact, pickupPoints, coverage] = await Promise.all([
    getContact(),
    branchesApi.pickupPoints(),
    deliveryApi.coverage(),
  ]);
  return { ...contact, pickupPoints, coverage };
});
