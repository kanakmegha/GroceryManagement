import React, { useState } from "react";
import { Pressable, StyleSheet, Text, View } from "react-native";

export interface ResearchConsentCardProps {
  visible: boolean;
  isSubmitting?: boolean;
  onDecide: (consented: boolean) => void;
}

/**
 * One-time explicit opt-in prompt for optional receipt research contribution.
 * Shared across iOS, Android, and Expo Web PWA.
 * Default is false (no preselected checkbox); does not interrupt normal OCR.
 */
export function ResearchConsentCard({
  visible,
  isSubmitting = false,
  onDecide,
}: ResearchConsentCardProps) {
  const [showPrivacyDetails, setShowPrivacyDetails] = useState(false);

  if (!visible) return null;

  return (
    <View style={styles.card} accessibilityRole="summary">
      <Text style={styles.title}>Help improve receipt recognition</Text>
      <Text style={styles.body}>
        Would you like to contribute eligible receipts to help improve our
        receipt extraction technology?
      </Text>
      <Text style={styles.body}>
        Your contributions may help improve product names, quantities, units,
        prices, totals and recognition of different receipt formats.
      </Text>
      <Text style={styles.note}>
        Participation is optional and does not affect normal receipt processing.
        You can withdraw consent or exclude individual receipts anytime in
        Settings.
      </Text>

      <Pressable
        onPress={() => setShowPrivacyDetails((prev) => !prev)}
        accessibilityRole="button"
      >
        <Text style={styles.link}>
          {showPrivacyDetails
            ? "Hide research data & privacy details"
            : "How research data & privacy work"}
        </Text>
      </Pressable>

      {showPrivacyDetails ? (
        <Text style={styles.details}>
          Personal identifiers (names, emails, phone numbers, addresses, order
          and payment IDs, user and household IDs) are redacted and verified
          before any eligible example enters our private research dataset.
          Receipts that fail privacy checks are rejected automatically.
        </Text>
      ) : null}

      <View style={styles.actions}>
        <Pressable
          onPress={() => onDecide(false)}
          disabled={isSubmitting}
          style={[styles.btn, styles.btnSecondary]}
          accessibilityRole="button"
          accessibilityLabel="No, I don't agree"
        >
          <Text style={styles.btnSecondaryText}>No, I don&apos;t agree</Text>
        </Pressable>
        <Pressable
          onPress={() => onDecide(true)}
          disabled={isSubmitting}
          style={[styles.btn, styles.btnPrimary]}
          accessibilityRole="button"
          accessibilityLabel="Yes, I agree"
        >
          <Text style={styles.btnPrimaryText}>Yes, I agree</Text>
        </Pressable>
      </View>
    </View>
  );
}

export interface ImageResearchConsentPromptProps {
  visible: boolean;
  isSubmitting?: boolean;
  onDecide: (consented: boolean) => void;
}

/**
 * Dedicated opt-in prompt for the new `sanitized_receipt_images` research purpose.
 * Shown to all authenticated users whose image_consent_state is `not_asked`,
 * regardless of prior receipt uploads or existing structured OCR consent.
 */
export function ImageResearchConsentPrompt({
  visible,
  isSubmitting = false,
  onDecide,
}: ImageResearchConsentPromptProps) {
  const [showDetails, setShowDetails] = useState(false);

  if (!visible) return null;

  return (
    <View style={styles.card} accessibilityRole="summary">
      <Text style={styles.title}>New option: Contribute sanitized receipt images</Text>
      <Text style={styles.body}>
        Would you like to contribute privacy-processed images of future receipts to help
        improve our OCR and receipt layout recognition?
      </Text>
      <Text style={styles.note}>
        This is a separate, optional choice from structured OCR text research. Previously
        uploaded receipts are not automatically included. You can withdraw anytime in Settings.
      </Text>

      <Pressable onPress={() => setShowDetails((prev) => !prev)} accessibilityRole="button">
        <Text style={styles.link}>
          {showDetails ? "Hide image privacy details" : "How sanitized image privacy works"}
        </Text>
      </Pressable>

      {showDetails ? (
        <Text style={styles.details}>
          Before contribution, images are stripped of EXIF metadata and processed to mask
          detected personal identifiers, QR codes, and barcodes. Sanitized images may be
          stored in a private third-party research repository. Automated redaction reduces
          exposure but cannot guarantee perfect anonymization.
        </Text>
      ) : null}

      <View style={styles.actions}>
        <Pressable
          onPress={() => onDecide(false)}
          disabled={isSubmitting}
          style={[styles.btn, styles.btnSecondary]}
          accessibilityRole="button"
          accessibilityLabel="No, don't contribute images"
        >
          <Text style={styles.btnSecondaryText}>No, thanks</Text>
        </Pressable>
        <Pressable
          onPress={() => onDecide(true)}
          disabled={isSubmitting}
          style={[styles.btn, styles.btnPrimary]}
          accessibilityRole="button"
          accessibilityLabel="Yes, contribute sanitized images"
        >
          <Text style={styles.btnPrimaryText}>Yes, I agree</Text>
        </Pressable>
      </View>
    </View>
  );
}

export interface ResearchConsentSettingsPanelProps {
  consented: boolean;
  imageConsented?: boolean;
  loading: boolean;
  submitting: boolean;
  error: string | null;
  onToggleConsent: (next: boolean) => void;
  onToggleImageConsent?: (next: boolean) => void;
  onRequestRemoval: () => void;
  onRetry: () => void;
  removalNotice?: string | null;
}

/**
 * Persistent Settings control for viewing, toggling, or withdrawing receipt research consent
 * (structured extraction data and optional sanitized receipt images independently)
 * and requesting removal of eligible contributed examples.
 */
export function ResearchConsentSettingsPanel({
  consented,
  imageConsented = false,
  loading,
  submitting,
  error,
  onToggleConsent,
  onToggleImageConsent,
  onRequestRemoval,
  onRetry,
  removalNotice,
}: ResearchConsentSettingsPanelProps) {
  return (
    <View style={styles.card}>
      <Text style={styles.title}>Receipt Research Contribution</Text>
      <Text style={styles.body}>
        Structured extraction data:{" "}
        <Text style={{ fontWeight: "700" }}>
          {loading ? "Checking…" : consented ? "Opted in" : "Off"}
        </Text>
      </Text>
      <Text style={styles.body}>
        Sanitized receipt images:{" "}
        <Text style={{ fontWeight: "700" }}>
          {loading ? "Checking…" : imageConsented ? "Opted in" : "Off"}
        </Text>
      </Text>
      <Text style={styles.note}>
        Sanitized images (with detected PII, QR codes, and barcodes masked) may be stored in a
        private third-party research repository for OCR improvement. Private repository access
        reduces exposure but does not guarantee zero privacy risk.
      </Text>
      {error ? (
        <View style={{ gap: 6 }}>
          <Text style={styles.errorText}>{error}</Text>
          <Pressable onPress={onRetry} style={[styles.btn, styles.btnSecondary]}>
            <Text style={styles.btnSecondaryText}>Retry</Text>
          </Pressable>
        </View>
      ) : null}
      {removalNotice ? <Text style={styles.note}>{removalNotice}</Text> : null}
      <View style={styles.actions}>
        <Pressable
          onPress={() => onToggleConsent(!consented)}
          disabled={loading || submitting}
          style={[styles.btn, consented ? styles.btnSecondary : styles.btnPrimary]}
          accessibilityRole="button"
        >
          <Text style={consented ? styles.btnSecondaryText : styles.btnPrimaryText}>
            {consented ? "Withdraw data consent" : "Opt in (data)"}
          </Text>
        </Pressable>
        {onToggleImageConsent ? (
          <Pressable
            onPress={() => onToggleImageConsent(!imageConsented)}
            disabled={loading || submitting}
            style={[styles.btn, imageConsented ? styles.btnSecondary : styles.btnPrimary]}
            accessibilityRole="button"
          >
            <Text style={imageConsented ? styles.btnSecondaryText : styles.btnPrimaryText}>
              {imageConsented ? "Withdraw image consent" : "Opt in (images)"}
            </Text>
          </Pressable>
        ) : null}
      </View>
      <Pressable
        onPress={onRequestRemoval}
        disabled={loading || submitting}
        style={[styles.btn, styles.btnSecondary, { marginTop: 6 }]}
        accessibilityRole="button"
      >
        <Text style={styles.btnSecondaryText}>Request data &amp; image removal</Text>
      </Pressable>
    </View>
  );
}

const styles = StyleSheet.create({
  card: {
    borderWidth: 1,
    borderColor: "#CBD5E1",
    borderRadius: 12,
    padding: 14,
    backgroundColor: "#F8FAFC",
    gap: 8,
    marginVertical: 8,
  },
  title: { fontSize: 15, fontWeight: "700", color: "#0F172A" },
  body: { fontSize: 13, color: "#334155", lineHeight: 18 },
  note: { fontSize: 12, color: "#475569", lineHeight: 17 },
  link: { fontSize: 12, fontWeight: "600", color: "#2563EB" },
  details: { fontSize: 12, color: "#475569", lineHeight: 17 },
  actions: { flexDirection: "row", gap: 10, marginTop: 4 },
  btn: {
    flex: 1,
    paddingVertical: 10,
    paddingHorizontal: 12,
    borderRadius: 8,
    alignItems: "center",
  },
  btnPrimary: { backgroundColor: "#16A34A" },
  btnSecondary: {
    backgroundColor: "#FFFFFF",
    borderWidth: 1,
    borderColor: "#CBD5E1",
  },
  btnPrimaryText: { color: "#FFFFFF", fontWeight: "600", fontSize: 13 },
  btnSecondaryText: { color: "#0F172A", fontWeight: "600", fontSize: 13 },
  errorText: { color: "#B91C1C", fontSize: 12, lineHeight: 16 },
});
