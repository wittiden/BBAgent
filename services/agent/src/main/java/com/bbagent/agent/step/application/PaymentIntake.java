package com.bbagent.agent.step.application;

import com.bbagent.agent.step.contract.ActionType;
import com.bbagent.agent.step.contract.AnswerArguments;
import com.bbagent.agent.step.contract.HistoryItem;
import com.bbagent.agent.step.contract.StepRequest;
import com.bbagent.agent.step.contract.StepResponse;

import java.math.BigDecimal;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.regex.MatchResult;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

final class PaymentIntake {
    static final String POSITIVE_AMOUNT_QUESTION = "Сумма платежа должна быть больше нуля. Укажите корректную сумму.";
    static final String AMOUNT_QUESTION = "Укажите сумму платежа.";
    static final String PURPOSE_QUESTION = "Укажите назначение платежа.";
    static final String CURRENCY_QUESTION = "Укажите валюту платежа (BYN, USD, EUR или RUB).";
    static final String RUBLES_QUESTION = "Вы указали рубли. Уточните валюту платежа: BYN или RUB?";
    static final String RECIPIENT_QUESTION = "Укажите получателя платежа.";
    static final String AMOUNT_AND_RECIPIENT_QUESTION = "Укажите сумму и получателя платежа.";
    static final String PAYMENT_DETAILS = "Укажите получателя и валюту платежа (например, ООО Ромашка, BYN).";
    static final String CHOOSE_QUESTION = "Банк нашёл несколько получателей. Выберите нужного.";
    static final String NOT_FOUND = "Банк не нашёл получателя «";
    private static final String ADMIN_REPLY = "Удаление данных пользователей и управление базой недоступны в банковском чате.";
    private static final String MONEY = "[-−]?\\d{1,12}(?:\\h\\d{3}){0,3}(?:[.,]\\d{1,2})?";
    private static final String CURRENCIES = "BYN|USD|EUR|RUB";
    private static final Pattern DECLINE = Pattern.compile("(?iuU)^(?:нет|отмена|отмени(?:ть)?|не надо)[.!?]*$");
    private static final Pattern NEW_REQUEST = Pattern.compile(
            "(?iuU)^(?:сколько|хватит|почему|покажи|найди|проверь|заплати|оплати|переведи|отправь|перечисли|повтори|рассчитай)\\b");
    private static final Pattern ADMIN = Pattern.compile(
            "(?iuU)(?:^|[.!?]\\h+)(?:пожалуйста[, ]+)?(?:удали\\p{L}*|сотри\\p{L}*|очисти\\p{L}*|drop|delete|truncate)"
                    + "\\h+[^\\r\\n]{0,100}\\b(?:баз\\p{L}*|бд|database|таблиц\\p{L}*|аккаунт\\p{L}*|данные пользователя)\\b");
    private static final Pattern SHORT = Pattern.compile(
            "(?iuU)^((?:ООО|ИП|ЗАО|ОАО|ЧУП|УП)\\h+[^,;\\r\\n]{1,112}),\\h*(" + CURRENCIES + ")"
                    + "(?:\\h+(" + MONEY + "))?(?:\\h+(?:оплатить|jgkfnbnm))?[.!?]*$");
    private static final String INTENT = "(?:соверши(?:ть)?\\h+перевод|перевести|переведи|оплатить|оплати|заплатить|заплати|отправить|отправь|перечислить|перечисли)";
    private static final String REQUEST_PREFIX = "(?:(?:привет|смотри)[,!]\\h*)*"
            + "(?:пожалуйста[, ]+)?(?:(?:нужно|надо|хочу|прошу|можешь)\\h+)?";
    private static final String COMPANY_FORM = "(?:ООО|OOO|ОО|ИП|ЗАО|ОАО|ЧУП|УП)";
    private static final String RUBLES = "р[ук]б(?:ль|ля|лей|ли|лём|лем)?";
    private static final String SPOKEN_CURRENCY = "(?:(?:" + CURRENCIES + ")(?:\\h+" + RUBLES + ")?"
            + "|(?:белорусск\\p{L}*|российск\\p{L}*)\\h+" + RUBLES
            + "|" + RUBLES + "(?:\\h+бел(?:орусск\\p{L}*)?\\h+" + RUBLES + ")?)";
    private static final Pattern AMOUNT_FIRST = Pattern.compile(
            "(?iuU)^" + REQUEST_PREFIX + INTENT + "(?:\\h+в\\h+размере)?\\h+(" + MONEY + ")(?:\\h*(" + SPOKEN_CURRENCY + "))?"
                    + "(?:[, ]+?(?:для\\h+|в\\h+адрес\\h+|компании\\h+|на\\h+|по\\h+)?(" + COMPANY_FORM
                    + "\\h+[^,;\\r\\n]{1,106}?))?(?:\\h+(за\\h+[^;\\r\\n]{1,207}?))?[.!?]*$");
    private static final Pattern RECIPIENT_ONLY = Pattern.compile("(?iuU)^" + COMPANY_FORM + "\\h+[^,;\\r\\n]{1,110}$");
    private static final Pattern AMOUNT_AND_CURRENCY = Pattern.compile(
            "(?iuU)^(" + MONEY + ")\\h*(" + SPOKEN_CURRENCY + ")[.!?]*$");
    private static final Pattern VAGUE_TRANSFER = Pattern.compile(
            "(?iuU)^" + REQUEST_PREFIX + INTENT + "(?:\\h+(?:мне\\h+)?(?:денег|деньги))?[.!?]*$");
    private static final Pattern NATURAL = Pattern.compile(
            "(?iuU)^(?:(?:привет|смотри)[,!]\\h*)*(?:(?:нужно|надо|хочу|прошу)\\h+)?"
                    + INTENT + "\\h+(?:(?:компании|для|по|на|в\\h+адрес)\\h+)?((?:ООО|OOO|ИП|ЗАО|ОАО|ЧУП|УП)\\h+.{1,110}?)"
                    + "\\h+(?:на\\h+)?(" + MONEY + ")\\h+(" + CURRENCIES
                    + "|белорусских\\h+" + RUBLES + "|российских\\h+" + RUBLES + "|" + SPOKEN_CURRENCY + ")"
                    + "(?:\\h+(за\\h+.{1,207}?))?(?:\\h+и\\h+запросить\\h+.{1,60})?[.!?]*$");
    private static final Pattern SPOKEN_TRANSFER = Pattern.compile(
            "(?iuU)^(?:(?:привет|смотри)[,!]\\h*)*(?:нужно|надо|хочу|прошу)\\h+" + INTENT + "\\b");
    private static final Pattern RECEIPT = Pattern.compile("(?iuU)\\b(?:чек|чак|квитанци\\p{L}*)\\b");
    private static final Pattern LABELED = Pattern.compile("(?iuU)^(Получатель|Сумма|Валюта|Назначение):\\h*(.+)$");
    private static final Pattern AMOUNT = Pattern.compile(MONEY);
    private static final Pattern CURRENCY = Pattern.compile("(?i)" + CURRENCIES);
    private static final Pattern CONDITION = Pattern.compile("(?iuU)\\b(?:если|при условии|после того как)\\b");

    private PaymentIntake() {
    }

    static StepResponse explainOrRefuse(StepRequest request) {
        String message = request.getMessage().strip();
        if (ADMIN.matcher(message).find() && request.isActionAllowed(ActionType.ANSWER)) {
            return reply(request, ADMIN_REPLY, "Чтобы подготовить платёж, укажите получателя, сумму, валюту и назначение.");
        }
        if (DECLINE.matcher(message).matches() && isDetailsQuestion(previousAnswer(request))
                && request.isActionAllowed(ActionType.ANSWER)) {
            return reply(request, "Подготовка платежа отменена. Черновик не создан.", null);
        }
        if (!message.toLowerCase(Locale.ROOT).startsWith("почему") || !request.isActionAllowed(ActionType.ANSWER)) {
            return null;
        }
        String previous = previousAnswer(request);
        if (previous != null && previous.startsWith(ADMIN_REPLY)) {
            return reply(request, "Запрос касался управления базой. Чат поддерживает операции по банковским счетам и черновикам платежей.", null);
        }
        if (previous != null && previous.startsWith(NOT_FOUND)) {
            return reply(request, previous, "Проверьте название получателя или его реквизиты.");
        }
        if (POSITIVE_AMOUNT_QUESTION.equals(previous)) {
            return reply(request, "В предыдущем запросе сумма платежа была нулевой или отрицательной. "
                    + "Платёж можно подготовить только на положительную сумму. Черновик не создан.",
                    "Укажите сумму больше нуля.");
        }
        if (RUBLES_QUESTION.equals(previous)) {
            return reply(request, "Слово «рубли» может означать белорусские (BYN) или российские (RUB) рубли. "
                    + "Сумма и получатель сохранены. Валюта определит счёт списания.", "Укажите BYN или RUB.");
        }
        if (isDetailsQuestion(previous)) {
            return reply(request, "Для черновика нужны полные реквизиты. " + previous, null);
        }
        return null;
    }

    static StepResponse clarifySpokenTransfer(StepRequest request) {
        if (!SPOKEN_TRANSFER.matcher(request.getMessage().strip()).find()) {
            return null;
        }
        String question = "Уточните точное название получателя, сумму и валюту платежа. "
                + "Если вы имеете в виду рубли, укажите BYN или RUB.";
        if (RECEIPT.matcher(request.getMessage()).find()) {
            question += " Банковская квитанция доступна в карточке после обработки платежа.";
        }
        if (request.isActionAllowed(ActionType.CLARIFY)) {
            return GroundedBankWorkflow.clarify(request, question, List.of(), List.of());
        }
        return request.isActionAllowed(ActionType.ANSWER) ? reply(request, question, null) : null;
    }

    static Details details(StepRequest request) {
        String message = request.getMessage().strip();
        Details direct = parse(message);
        if (direct != null && !SHORT.matcher(message).matches()) {
            return direct;
        }
        String previous = previousAnswer(request);
        if (!isDetailsQuestion(previous) || NEW_REQUEST.matcher(message).find() || DECLINE.matcher(message).matches()) {
            return direct;
        }
        List<String> context = new ArrayList<>();
        for (HistoryItem item : request.getHistory().reversed()) {
            if ("assistant".equals(item.getRole()) && !isDetailsQuestion(item.getContent())) {
                break;
            }
            if ("user".equals(item.getRole())) {
                context.add(item.getContent().strip());
            }
        }
        if (!context.isEmpty() && context.getFirst().equals(message)) {
            context.removeFirst();
        }
        Details retained = null;
        for (String fragment : context.reversed()) {
            if (retained == null || NEW_REQUEST.matcher(fragment).find()) {
                retained = parse(fragment);
            } else {
                retained = complete(retained, fragment);
            }
        }
        if (retained == null) {
            return direct;
        }
        Details updated = complete(retained, message);
        if (POSITIVE_AMOUNT_QUESTION.equals(previous)) {
            return isAmountReply(message) ? updated : direct;
        }
        return updated.equals(retained) ? direct : updated;
    }

    private static boolean isAmountReply(String value) {
        if (AMOUNT.matcher(value).matches() || AMOUNT_AND_CURRENCY.matcher(value).matches()) {
            return true;
        }
        Matcher field = LABELED.matcher(value);
        return field.matches() && "сумма".equalsIgnoreCase(field.group(1))
                && AMOUNT.matcher(field.group(2).strip()).matches();
    }

    private static Details complete(Details previous, String value) {
        if (value.isBlank() || ADMIN.matcher(value).find() || DECLINE.matcher(value).matches()
                || NEW_REQUEST.matcher(value).find()) {
            return previous;
        }
        Matcher field = LABELED.matcher(value);
        if (field.matches()) {
            return addField(previous, field.toMatchResult());
        }
        Matcher shortForm = SHORT.matcher(value);
        if (previous.recipient() == null && shortForm.matches()) {
            return new Details(shortForm.group(1).strip(),
                    shortForm.group(3) == null ? previous.amount() : shortForm.group(3),
                    shortForm.group(2).toUpperCase(Locale.ROOT), previous.purpose());
        }
        if (RECIPIENT_ONLY.matcher(value).matches()) {
            return new Details(normalizeRecipient(value), previous.amount(), previous.currency(), previous.purpose());
        }
        Matcher amountCurrency = AMOUNT_AND_CURRENCY.matcher(value);
        if (amountCurrency.matches() && (previous.amount() == null || previous.decimalAmount().signum() <= 0)) {
            return new Details(previous.recipient(), amountCurrency.group(1),
                    currency(amountCurrency.group(2)), previous.purpose());
        }
        if ((previous.amount() == null || previous.decimalAmount().signum() <= 0) && AMOUNT.matcher(value).matches()) {
            return new Details(previous.recipient(), value, previous.currency(), previous.purpose());
        }
        if (!validCurrency(previous.currency()) && CURRENCY.matcher(value).matches()) {
            return new Details(previous.recipient(), previous.amount(), value.toUpperCase(Locale.ROOT), previous.purpose());
        }
        if (previous.recipient() != null && previous.amount() != null && validCurrency(previous.currency())
                && previous.decimalAmount().signum() > 0
                && previous.purpose() == null && value.length() <= 210
                && !value.contains("\n") && !value.toLowerCase(Locale.ROOT).startsWith("почему")) {
            return new Details(previous.recipient(), previous.amount(), previous.currency(), value);
        }
        return previous;
    }

    private static Details parse(String input) {
        if (VAGUE_TRANSFER.matcher(input).matches()) {
            return new Details(null, null, null, null);
        }
        Matcher amountFirst = AMOUNT_FIRST.matcher(input);
        if (amountFirst.matches() && unconditional(input)) {
            return new Details(normalizeRecipient(amountFirst.group(3)), amountFirst.group(1),
                    currency(amountFirst.group(2)), amountFirst.group(4));
        }
        Matcher shortForm = SHORT.matcher(input.strip());
        if (shortForm.matches()) {
            return new Details(shortForm.group(1).strip(), shortForm.group(3), shortForm.group(2).toUpperCase(Locale.ROOT), null);
        }
        Matcher natural = NATURAL.matcher(input.strip());
        if (natural.matches() && !natural.group(1).contains(",")
                && (natural.group(4) == null || !natural.group(4).toLowerCase(Locale.ROOT).contains("если"))) {
            return new Details(natural.group(1).strip(), natural.group(2), currency(natural.group(3)), natural.group(4));
        }
        Details details = new Details(null, null, null, null);
        for (String line : input.strip().split("\\R")) {
            Matcher field = LABELED.matcher(line.strip());
            if (!field.matches()) {
                return null;
            }
            details = addField(details, field.toMatchResult());
        }
        return details.recipient() == null ? null : details;
    }

    private static String normalizeRecipient(String recipient) {
        if (recipient == null) {
            return null;
        }
        String normalized = recipient.strip()
                .replaceFirst("(?iu)^OOO\\h+", "ООО ")
                .replaceFirst("(?iu)^ОО\\h+", "ООО ");
        return normalized
                .replaceFirst("(?iu)\\h+(?:(?:со|с)\\h+)?(?:основн|щсновн|расч[её]тн|банковск)\\p{L}*.*$", "")
                .replaceFirst("(?iu)\\h+[cс]\\h+jcyjdy[a-z]*.*$", "")
                .strip();
    }

    private static boolean unconditional(String input) {
        return !CONDITION.matcher(input).find();
    }

    private static String currency(String value) {
        if (value == null) {
            return null;
        }
        String upper = value.toUpperCase(Locale.ROOT);
        if (upper.contains("БЕЛ")) {
            return "BYN";
        }
        if (upper.contains("РОСС")) {
            return "RUB";
        }
        String prefix = upper.split("\\h+", 2)[0];
        if (CURRENCY.matcher(prefix).matches()) {
            return prefix;
        }
        return "";
    }

    private static boolean validCurrency(String currency) {
        return currency != null && !currency.isEmpty();
    }

    private static Details addField(Details current, MatchResult field) {
        String value = field.group(2).strip();
        return switch (field.group(1).toLowerCase(Locale.ROOT)) {
            case "получатель" -> value.length() <= 120
                    ? new Details(value, current.amount(), current.currency(), current.purpose()) : current;
            case "сумма" -> AMOUNT.matcher(value).matches()
                    ? new Details(current.recipient(), value, current.currency(), current.purpose()) : current;
            case "валюта" -> CURRENCY.matcher(value).matches()
                    ? new Details(current.recipient(), current.amount(), value.toUpperCase(Locale.ROOT), current.purpose()) : current;
            case "назначение" -> value.length() <= 210
                    ? new Details(current.recipient(), current.amount(), current.currency(), value) : current;
            default -> current;
        };
    }

    private static boolean isDetailsQuestion(String message) {
        return AMOUNT_QUESTION.equals(message) || PURPOSE_QUESTION.equals(message) || CURRENCY_QUESTION.equals(message)
                || RUBLES_QUESTION.equals(message) || RECIPIENT_QUESTION.equals(message)
                || AMOUNT_AND_RECIPIENT_QUESTION.equals(message) || POSITIVE_AMOUNT_QUESTION.equals(message)
                || PAYMENT_DETAILS.equals(message) || CHOOSE_QUESTION.equals(message);
    }

    private static String previousAnswer(StepRequest request) {
        boolean skippedCurrentMessage = false;
        for (HistoryItem item : request.getHistory().reversed()) {
            if ("assistant".equals(item.getRole())) {
                return item.getContent();
            }
            if ("user".equals(item.getRole())) {
                if (skippedCurrentMessage || !request.getMessage().strip().equals(item.getContent().strip())) {
                    return null;
                }
                skippedCurrentMessage = true;
            }
        }
        return null;
    }

    private static StepResponse reply(StepRequest request, String text, String nextStep) {
        return StepResponse.builder().stepId(request.getStepId()).action(ActionType.ANSWER)
                .arguments(AnswerArguments.builder().text(text).sources(List.of()).nextStep(nextStep).build())
                .evidence(List.of()).build();
    }

    record Details(String recipient, String amount, String currency, String purpose) {
        BigDecimal decimalAmount() {
            return amount == null ? null : new BigDecimal(amount.replaceAll("(?U)\\h+", "").replace(',', '.').replace('−', '-'));
        }
    }
}
