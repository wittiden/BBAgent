package com.bbagent.agent.step.application.context;

import com.bbagent.agent.step.contract.HistoryItem;
import com.bbagent.agent.step.contract.Observation;
import com.bbagent.agent.step.contract.StepRequest;
import com.bbagent.agent.step.application.port.LlmPrompt;
import com.bbagent.agent.step.application.port.LlmPromptMetadata;
import tools.jackson.core.JacksonException;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.cfg.DateTimeFeature;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ArrayNode;
import tools.jackson.databind.node.JsonNodeFactory;
import tools.jackson.databind.node.ObjectNode;

import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.regex.Pattern;

public final class PromptContextBuilder {

    private static final Pattern UNTRUSTED_OPEN_TAG_PATTERN = Pattern.compile(
            "(?i)<(untrusted_|user_message|step_context|system)"
    );
    private static final Set<String> MODEL_FIELDS = Set.of(
            "id", "kind", "source", "accounts", "account_id", "name", "display_name", "label",
            "preferred_for_debit", "candidates", "candidate_id", "counterparty_id", "counterparty_name",
            "recipient", "balance", "available", "currency",
            "transactions", "transaction_id", "document", "document_id", "document_date", "payment_id", "amount",
            "purpose", "execution_date", "source_document_id", "min_balance",
            "date", "date_from", "date_to", "direction", "cursor", "next_cursor", "forecast", "forecast_id",
            "forecast_amount", "projected_balance", "shortfall", "incoming", "outgoing", "expected",
            "assumptions", "data_gaps", "status", "display_status", "stage", "reason", "next_step",
            "target_date", "horizon_days",
            "rejection", "rule_id", "rule_version", "severity", "rules", "version", "title", "excerpt",
            "available_amount", "requested_amount", "deficit_amount", "bank_operation", "missing_fields",
            "remaining_balance", "projected_available", "draft", "draft_id", "draft_version",
            "pre_balance", "post_balance", "calculation_date"
    );

    private final ObjectMapper objectMapper;
    private final SecretScrubber secretScrubber;
    private final PiiTokenizer piiTokenizer;
    private final boolean piiTokenizationEnabled;

    public PromptContextBuilder() {
        this(defaultObjectMapper(), new SecretScrubber(), new PiiTokenizer(), false);
    }

    public PromptContextBuilder(ObjectMapper objectMapper) {
        this(objectMapper, new SecretScrubber(), new PiiTokenizer(), false);
    }

    public PromptContextBuilder(ObjectMapper objectMapper, boolean piiTokenizationEnabled) {
        this(objectMapper, new SecretScrubber(), new PiiTokenizer(), piiTokenizationEnabled);
    }

    PromptContextBuilder(ObjectMapper objectMapper, SecretScrubber secretScrubber) {
        this(objectMapper, secretScrubber, new PiiTokenizer(), false);
    }

    PromptContextBuilder(
            ObjectMapper objectMapper,
            SecretScrubber secretScrubber,
            PiiTokenizer piiTokenizer,
            boolean piiTokenizationEnabled
    ) {
        this.objectMapper = Objects.requireNonNull(objectMapper, "objectMapper must not be null")
                .rebuild().disable(DateTimeFeature.WRITE_DATES_AS_TIMESTAMPS).build();
        this.secretScrubber = Objects.requireNonNull(secretScrubber, "secretScrubber must not be null");
        this.piiTokenizer = Objects.requireNonNull(piiTokenizer, "piiTokenizer must not be null");
        this.piiTokenizationEnabled = piiTokenizationEnabled;
    }

    public boolean isPiiTokenizationEnabled() {
        return piiTokenizationEnabled;
    }

    public LlmPrompt build(StepRequest request) {
        return buildInternal(request, piiTokenizationEnabled).prompt();
    }

    public TokenizedPrompt buildTokenized(StepRequest request) {
        return buildInternal(request, true);
    }

    private TokenizedPrompt buildInternal(StepRequest request, boolean tokenizePii) {
        Objects.requireNonNull(request, "request must not be null");

        PiiTokenizer.TokenMap tokenMap = piiTokenizer.newTokenMap();
        List<String> allowedActions = copyNonNullStrings(request.getAllowedActions());
        List<HistoryItem> history = request.getHistory() == null ? List.of() : request.getHistory();
        List<Observation> observations = request.getObservations() == null ? List.of() : request.getObservations();
        List<Observation> contextObservations = tokenizePii && observations.size() > 15
                ? observations.subList(observations.size() - 15, observations.size()) : observations;
        List<String> observationIds = extractObservationIds(contextObservations);
        ArrayNode observationData = scrubItemsToArray(contextObservations);
        if (tokenizePii) {
            observationData = (ArrayNode) minimize(observationData);
            piiTokenizer.tokenizeNode(observationData, tokenMap);
        }

        String stepContextJson = serializeJsonSafely(buildStepContextNode(request, allowedActions, observationIds));
        String rawMessage = secretScrubber.scrubText(request.getMessage() == null ? "" : request.getMessage());
        String maybeTokenizedMessage = tokenizePii ? piiTokenizer.tokenizeText(rawMessage, tokenMap) : rawMessage;
        String sanitizedMessage = escapePlainTextBreakouts(maybeTokenizedMessage);
        ArrayNode historyData = tokenizePii ? JsonNodeFactory.instance.arrayNode() : scrubItemsToArray(history);
        if (tokenizePii) {
            history.reversed().stream().filter(Objects::nonNull)
                    .limit(10).toList().reversed().forEach(item -> {
                        ObjectNode entry = historyData.addObject();
                        if (item.getRole() != null) {
                            entry.put("role", item.getRole());
                        }
                        if (item.getAction() != null) {
                            entry.put("action", item.getAction());
                        }
                        if (item.getContent() != null && !item.getContent().isBlank()) {
                            String scrubbed = secretScrubber.scrubText(item.getContent());
                            String tokenized = piiTokenizer.tokenizeText(scrubbed, tokenMap)
                                    .replaceAll("<(?:PASSPORT|PERSONAL_ID|ADDRESS)_\\d+>", "[EXCLUDED]");
                            entry.put("content", tokenized.length() > 600 ? tokenized.substring(0, 600) : tokenized);
                        }
                    });
        }
        String historyJson = serializeJsonSafely(historyData);
        String observationsJson = serializeJsonSafely(tokenizePii
                ? piiTokenizer.tokenizeNode(observationData, tokenMap) : observationData);

        String contextPayload = """
                <step_context>
                %s
                </step_context>
                <user_message untrusted="true">
                %s
                </user_message>
                <untrusted_history>
                %s
                </untrusted_history>
                <untrusted_observations>
                %s
                </untrusted_observations>""".formatted(
                stepContextJson,
                sanitizedMessage,
                historyJson,
                observationsJson
        );

        Map<String, String> attributes = new LinkedHashMap<>();
        attributes.put("schema_version", String.valueOf(request.getSchemaVersion()));
        attributes.put("history_count", String.valueOf(countNonNull(history)));
        attributes.put("observation_count", String.valueOf(countNonNull(observations)));

        LlmPromptMetadata metadata = new LlmPromptMetadata(
                request.getRunId(),
                request.getStepId(),
                request.getTraceId(),
                allowedActions,
                Collections.unmodifiableMap(attributes)
        );

        return new TokenizedPrompt(
                LlmPrompt.of(DialogInstructions.SYSTEM_INSTRUCTIONS, contextPayload, metadata),
                tokenMap
        );
    }

    public record TokenizedPrompt(LlmPrompt prompt, PiiTokenizer.TokenMap tokenMap) {
    }

    private JsonNode minimize(JsonNode value) {
        if (value.isObject()) {
            ObjectNode cleaned = JsonNodeFactory.instance.objectNode();
            value.properties().stream().filter(entry -> MODEL_FIELDS.contains(entry.getKey()))
                    .forEach(entry -> cleaned.set(entry.getKey(), minimize(entry.getValue())));
            return cleaned;
        }
        if (value.isArray()) {
            ArrayNode cleaned = JsonNodeFactory.instance.arrayNode();
            value.valueStream().limit(25).forEach(item -> cleaned.add(minimize(item)));
            return cleaned;
        }
        if (value.isString() && value.asText().length() > 2000) {
            return JsonNodeFactory.instance.stringNode(value.asText().substring(0, 2000));
        }
        return value;
    }

    private ObjectNode buildStepContextNode(
            StepRequest request,
            List<String> allowedActions,
            List<String> observationIds
    ) {
        ObjectNode root = JsonNodeFactory.instance.objectNode();
        putTextOrNull(root, "run_id", request.getRunId());
        putTextOrNull(root, "step_id", request.getStepId());
        putTextOrNull(root, "trace_id", request.getTraceId());
        root.set("allowed_actions", toStringArrayNode(allowedActions));
        root.set("available_observation_ids", toStringArrayNode(observationIds));
        return root;
    }

    private void putTextOrNull(ObjectNode node, String field, String value) {
        if (value == null) {
            node.putNull(field);
        } else {
            node.put(field, secretScrubber.scrubText(value));
        }
    }

    private ArrayNode toStringArrayNode(List<String> values) {
        ArrayNode array = JsonNodeFactory.instance.arrayNode(values.size());
        for (String value : values) {
            array.add(secretScrubber.scrubText(value));
        }
        return array;
    }

    private ArrayNode scrubItemsToArray(List<?> items) {
        ArrayNode array = JsonNodeFactory.instance.arrayNode(items.size());
        for (Object item : items) {
            if (item != null) {
                JsonNode tree = objectMapper.valueToTree(item);
                array.add(secretScrubber.scrubNode(tree));
            }
        }
        return array;
    }

    private List<String> copyNonNullStrings(List<String> values) {
        if (values == null || values.isEmpty()) {
            return List.of();
        }
        List<String> copy = new ArrayList<>(values.size());
        for (String value : values) {
            if (value != null) {
                copy.add(value);
            }
        }
        return Collections.unmodifiableList(copy);
    }

    private List<String> extractObservationIds(List<Observation> observations) {
        List<String> ids = new ArrayList<>(observations.size());
        for (Observation observation : observations) {
            if (observation != null && observation.getId() != null) {
                ids.add(observation.getId());
            }
        }
        return Collections.unmodifiableList(ids);
    }

    private int countNonNull(List<?> items) {
        int count = 0;
        for (Object item : items) {
            if (item != null) {
                count++;
            }
        }
        return count;
    }

    private String serializeJsonSafely(JsonNode node) {
        try {
            String json = objectMapper.writeValueAsString(node);
            return escapeJsonTagBreakouts(json);
        } catch (JacksonException ex) {
            throw new IllegalStateException("Failed to serialize prompt context JSON", ex);
        }
    }

    private String escapeJsonTagBreakouts(String json) {
        String escaped = json.replace("</", "\\u003c/");
        return UNTRUSTED_OPEN_TAG_PATTERN.matcher(escaped).replaceAll("\\\\u003c$1");
    }

    private String escapePlainTextBreakouts(String text) {
        String escaped = text.replace("</", "< /");
        return UNTRUSTED_OPEN_TAG_PATTERN.matcher(escaped).replaceAll("< $1");
    }

    private static ObjectMapper defaultObjectMapper() {
        return JsonMapper.builder().disable(DateTimeFeature.WRITE_DATES_AS_TIMESTAMPS).build();
    }
}
