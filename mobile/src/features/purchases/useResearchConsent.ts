import { useCallback, useEffect, useState } from "react";
import { useApiClient } from "../auth/useApiClient";
import { useHousehold } from "../auth/HouseholdContext";

export type ImageConsentState = "not_asked" | "accepted" | "declined";

export interface ResearchConsentState {
  purpose: string;
  consent_version: string;
  consented: boolean;
  image_consented: boolean;
  image_consent_state: ImageConsentState;
  image_answered: boolean;
  answered: boolean;
  consented_at: string | null;
  withdrawn_at: string | null;
}

const FAIL_CLOSED_STATE: ResearchConsentState = {
  purpose: "structured_ocr_research",
  consent_version: "2026-12-v2",
  consented: false,
  image_consented: false,
  image_consent_state: "not_asked",
  image_answered: false,
  answered: false,
  consented_at: null,
  withdrawn_at: null,
};

/**
 * Manages household-scoped receipt research consent state.
 * Fails closed: if the API is unreachable or returns an error, `consented` is always `false`.
 */
export function useResearchConsent() {
  const apiClient = useApiClient();
  const { activeHouseholdId } = useHousehold();
  const householdId = activeHouseholdId ?? null;

  const [consent, setConsent] = useState<ResearchConsentState>(FAIL_CLOSED_STATE);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [excludedPurchaseIds, setExcludedPurchaseIds] = useState<Record<string, boolean>>({});

  const refresh = useCallback(async () => {
    if (!householdId) {
      setConsent(FAIL_CLOSED_STATE);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const res = await apiClient.request<ResearchConsentState>("/api/v1/research-consent", {
        method: "GET",
      });
      const imgState: ImageConsentState =
        res?.image_consent_state ??
        (res?.image_consented ? "accepted" : "not_asked");
      setConsent({
        ...FAIL_CLOSED_STATE,
        ...res,
        consented: Boolean(res?.consented && !res?.withdrawn_at),
        image_consented: imgState === "accepted",
        image_consent_state: imgState,
        image_answered: Boolean(res?.image_answered ?? imgState !== "not_asked"),
      });
    } catch (err) {
      // Fail closed: never assume consent if the API request fails or is offline.
      setConsent(FAIL_CLOSED_STATE);
      setError(
        err instanceof Error
          ? err.message
          : "Could not load research consent status. Participation remains off."
      );
    } finally {
      setLoading(false);
    }
  }, [apiClient, householdId]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const setConsentDecision = useCallback(
    async (
      consented: boolean,
      purpose: "structured_ocr_research" | "sanitized_receipt_images" = "structured_ocr_research"
    ): Promise<boolean> => {
      if (!householdId) return false;
      setSubmitting(true);
      setError(null);
      try {
        const res = await apiClient.request<ResearchConsentState>("/api/v1/research-consent", {
          method: "PUT",
          body: JSON.stringify({ consented, purpose }),
        });
        const imgState: ImageConsentState =
          res?.image_consent_state ??
          (res?.image_consented ? "accepted" : purpose === "sanitized_receipt_images" ? (consented ? "accepted" : "declined") : "not_asked");
        setConsent({
          ...FAIL_CLOSED_STATE,
          ...res,
          consented: Boolean(res?.consented),
          image_consented: imgState === "accepted",
          image_consent_state: imgState,
          image_answered: Boolean(res?.image_answered ?? imgState !== "not_asked"),
        });
        return true;
      } catch (err) {
        setError(
          err instanceof Error
            ? err.message
            : "Could not save your preference. Please try again."
        );
        return false;
      } finally {
        setSubmitting(false);
      }
    },
    [apiClient, householdId]
  );

  const excludePurchase = useCallback(
    async (purchaseId: string): Promise<boolean> => {
      if (!householdId) return false;
      setSubmitting(true);
      setError(null);
      try {
        await apiClient.request(`/api/v1/research-consent/purchases/${purchaseId}/exclude`, {
          method: "POST",
        });
        setExcludedPurchaseIds((prev) => ({ ...prev, [purchaseId]: true }));
        return true;
      } catch (err) {
        setError(
          err instanceof Error ? err.message : "Could not exclude this receipt. Please retry."
        );
        return false;
      } finally {
        setSubmitting(false);
      }
    },
    [apiClient, householdId]
  );

  const requestRemoval = useCallback(async (): Promise<{
    marked_for_removal: number;
    note: string;
  } | null> => {
    if (!householdId) return null;
    setSubmitting(true);
    setError(null);
    try {
      return await apiClient.request<{ marked_for_removal: number; note: string }>(
        "/api/v1/research-consent/removal-request",
        { method: "POST" }
      );
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Could not submit removal request. Please retry."
      );
      return null;
    } finally {
      setSubmitting(false);
    }
  }, [apiClient, householdId]);

  return {
    householdId,
    consent,
    loading,
    submitting,
    error,
    excludedPurchaseIds,
    refresh,
    setConsentDecision,
    excludePurchase,
    requestRemoval,
  };
}
