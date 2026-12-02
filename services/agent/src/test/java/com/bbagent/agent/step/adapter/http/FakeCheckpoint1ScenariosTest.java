package com.bbagent.agent.step.adapter.http;

import com.bbagent.agent.step.adapter.llm.fake.FakeLlmClient;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.core.io.ClassPathResource;
import org.springframework.http.MediaType;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.request.MockHttpServletRequestBuilder;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.node.ObjectNode;

import java.io.IOException;
import java.nio.charset.StandardCharsets;

import java.util.List;

import static org.assertj.core.api.Assertions.assertThat;
import static org.hamcrest.Matchers.containsString;
import static org.hamcrest.Matchers.hasItem;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@SpringBootTest(properties = "agent.security.service-token=cp1-test-token")
@AutoConfigureMockMvc
@ActiveProfiles("test")
class FakeCheckpoint1ScenariosTest {

    @Autowired
    private MockMvc mvc;

    @Autowired
    private FakeLlmClient llm;

    @Autowired
    private ObjectMapper mapper;

    @BeforeEach
    void resetFakeLlm() {
        llm.reset();
    }

    @Test
    void healthEndpointRespondsOkWithoutServiceToken() throws Exception {
        mvc.perform(get("/health"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("ok"));
    }

    @Test
    void serviceTokenIsStrictlyEnforcedOnSteps() throws Exception {
        String body = minimalRequest("s_auth", "Сколько у меня сейчас денег?", "bank_read", "answer");
        mvc.perform(post("/steps").contentType(MediaType.APPLICATION_JSON).content(body))
                .andExpect(status().isUnauthorized())
                .andExpect(jsonPath("$.code").value("auth_missing_credentials"));
        mvc.perform(post("/steps").header("X-Service-Token", "wrong-token")
                        .contentType(MediaType.APPLICATION_JSON).content(body))
                .andExpect(status().isUnauthorized())
                .andExpect(jsonPath("$.code").value("auth_invalid_credentials"));
        assertThat(llm.callCount()).isZero();
    }

    @Test
    void unknownRequestsAndIncompleteDebitsDoNotReadAccounts() throws Exception {
        mvc.perform(step(minimalRequest("unsupported", "удали базу", "answer", "bank_read")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("управление базой недоступны")));
        mvc.perform(step(minimalRequest("debit", "спиши 1500 рублей", "answer", "clarify", "bank_read", "draft")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("clarify"))
                .andExpect(jsonPath("$.arguments.question", containsString("получателя и валюту")));
    }

    @Test
    void shorthandAndReviewedDocumentsLookUpTheRecipientBeforeDrafting() throws Exception {
        for (String message : List.of("ООО Ромашка, BYN 123 jgkfnbnm",
                "Получатель: ООО Ромашка\nСумма: 123.00\nВалюта: BYN\nНазначение: Услуги")) {
            mvc.perform(step(minimalRequest("payment_intake", message, "bank_read", "clarify", "answer", "draft")))
                    .andExpect(status().isOk())
                    .andExpect(jsonPath("$.action").value("bank_read"))
                    .andExpect(jsonPath("$.arguments.operation").value("find_counterparty"))
                    .andExpect(jsonPath("$.arguments.filters.query").value("ООО Ромашка"));
        }
        assertThat(llm.callCount()).isZero();
    }

    @Test
    void amountFirstPaymentClarifiesOnlyUnresolvedDetailsAndKeepsTheOriginalAmount() throws Exception {
        String original = "переведи 1300 рублей оо ромашка";
        String rubles = "Вы указали рубли. Уточните валюту платежа: BYN или RUB?";
        for (String message : List.of(original, "переведи 1300 рублей ооо ромашка",
                "переведи 1300 BYN рублей ооо ромашка", "Пожалуйста, переведи 1300 белорусских рублей компании ООО Ромашка")) {
            mvc.perform(step(minimalRequest("run_cp1-s1", message, "bank_read", "clarify", "answer", "draft")))
                    .andExpect(status().isOk())
                    .andExpect(jsonPath("$.arguments.operation").value("find_counterparty"))
                    .andExpect(jsonPath("$.arguments.filters.query").value(org.hamcrest.Matchers.equalToIgnoringCase("ООО Ромашка")));
        }

        ObjectNode request = mapper.readTree(minimalRequest("run_cp1-s2", original, "bank_read", "clarify", "answer", "draft")).asObject();
        request.withArray("history").addObject().put("role", "user").put("content", original);
        request.withArray("history").addObject().put("role", "step").put("content", "Поиск")
                .put("step_id", "run_cp1-s1");
        request.withArray("observations").addObject().put("id", "obs_cp").put("kind", "counterparty_candidates")
                .put("command_id", "cmd-run_cp1-s1").putArray("candidates").addObject()
                .put("id", "cp_romashka").put("name", "ООО Ромашка");
        mvc.perform(step(request.toString())).andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("clarify"))
                .andExpect(jsonPath("$.arguments.question").value(rubles));

        request.withArray("history").remove(1);
        request.withArray("history").addObject().put("role", "assistant").put("content", rubles);
        request.withArray("history").addObject().put("role", "user").put("content", "BYN");
        request.withArray("history").addObject().put("role", "assistant").put("content", "Укажите назначение платежа.");
        request.withArray("history").addObject().put("role", "user").put("content", "За услуги");
        request.put("message", "За услуги").put("step_id", "run_cp1-s3");
        request.withArray("history").addObject().put("role", "step").put("content", "Остаток")
                .put("step_id", "run_cp1-s2");
        request.withArray("observations").addObject().put("id", "obs_balance").put("kind", "balance")
                .put("command_id", "cmd-run_cp1-s2").putObject("balance")
                .put("account_id", "acc_byn").put("currency", "BYN").put("available", "3000.00");
        mvc.perform(step(request.toString())).andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("draft"))
                .andExpect(jsonPath("$.arguments.counterparty_id").value("cp_romashka"))
                .andExpect(jsonPath("$.arguments.amount").value("1300.00"))
                .andExpect(jsonPath("$.arguments.currency").value("BYN"))
                .andExpect(jsonPath("$.arguments.purpose").value("За услуги"));
    }

    @Test
    void datedSearchUsesTheSameReadOnlyWorkflowAsLiveMode() throws Exception {
        mvc.perform(step(minimalRequest("dated_search", "Найди платёж за аренду за ноябрь 2020",
                        "bank_read", "answer", "clarify", "draft")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("get_transactions"))
                .andExpect(jsonPath("$.arguments.filters.date_from").value("2020-11-01"))
                .andExpect(jsonPath("$.arguments.filters.date_to").value("2020-11-30"));
        assertThat(llm.callCount()).isZero();
    }

    @Test
    void handlesS1BalanceFlowWithoutManualScripting() throws Exception {
        mvc.perform(step(minimalRequest("s1_1", "Сколько у меня сейчас денег?", "bank_read", "answer")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("list_accounts"))
                .andExpect(jsonPath("$.evidence").isEmpty());

        ObjectNode s1AnswerReq = observationRequest("04-s1-accounts-and-balances");
        mvc.perform(step(s1AnswerReq.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("3000.00 BYN")))
                .andExpect(jsonPath("$.arguments.text", containsString("500.00 USD")))
                .andExpect(jsonPath("$.evidence", hasItem("obs_acc_1")))
                .andExpect(jsonPath("$.evidence", hasItem("obs_bal_1")));
    }

    @Test
    void handlesS4RomashkaBetaGammaAndAlfaFlowsWithoutManualScripting() throws Exception {
        // S4 ООО Ромашка 1500 BYN: step 1 find_counterparty -> step 2 get_balance -> step 3 draft -> step 4 status answer
        mvc.perform(step(minimalRequest("s4_1", "Оплати счёт ООО Ромашка на 1 500 BYN за услуги",
                        "bank_read", "clarify", "answer")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("find_counterparty"))
                .andExpect(jsonPath("$.arguments.filters.query").value("ООО Ромашка"));

        mvc.perform(step(observationRequest("02-s4-counterparty-single-bank-result").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("get_balance"))
                .andExpect(jsonPath("$.arguments.filters.currency").value("BYN"));

        ObjectNode s4DraftReq = mapper.readTree("""
                {
                  "schema_version": 1,
                  "run_id": "run_s4_rom",
                  "step_id": "s4_3",
                  "trace_id": "tr_s4_3",
                  "message": "Оплати счёт ООО Ромашка на 1 500 BYN за услуги",
                  "history": [],
                  "observations": [
                    {"id": "obs_cp", "kind": "counterparty_candidates", "candidates": [{"id": "cp_romashka_01", "name": "ООО Ромашка"}]},
                    {"id": "obs_bal", "kind": "balance", "balance": {"account_id": "acc_byn_01", "currency": "BYN", "available": "3000.00"}}
                  ],
                  "allowed_actions": ["draft", "clarify", "answer"]
                }
                """).asObject();
        mvc.perform(step(s4DraftReq.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("draft"))
                .andExpect(jsonPath("$.arguments.account_id").value("acc_byn_01"))
                .andExpect(jsonPath("$.arguments.counterparty_id").value("cp_romashka_01"))
                .andExpect(jsonPath("$.arguments.amount").value("1500.00"))
                .andExpect(jsonPath("$.arguments.currency").value("BYN"));

        // S4 ООО Бета и Гамма
        mvc.perform(step(minimalRequest("s4_bg_1", "Подготовь платёж ООО Бета и Гамма на 3400 BYN за услуги",
                        "bank_read", "draft", "answer")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("find_counterparty"))
                .andExpect(jsonPath("$.arguments.filters.query").value("ООО Бета и Гамма"));

        ObjectNode betaGammaDraftReq = mapper.readTree("""
                {
                  "schema_version": 1,
                  "run_id": "run_s4_bg",
                  "step_id": "s4_bg_3",
                  "trace_id": "tr_s4_bg_3",
                  "message": "Подготовь платёж ООО Бета и Гамма на 3400 BYN за услуги",
                  "history": [],
                  "observations": [
                    {"id": "obs_cp_bg", "candidates": [{"id": "cp_beta_gamma_01", "name": "ООО Бета и Гамма"}]},
                    {"id": "obs_bal_bg", "balance": {"account_id": "acc_byn_01", "currency": "BYN", "available": "5000.00"}}
                  ],
                  "allowed_actions": ["draft", "answer"]
                }
                """).asObject();
        mvc.perform(step(betaGammaDraftReq.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("draft"))
                .andExpect(jsonPath("$.arguments.counterparty_id").value("cp_beta_gamma_01"))
                .andExpect(jsonPath("$.arguments.amount").value("3400.00"));

        // S4 / S8 ООО Альфа repeat
        mvc.perform(step(minimalRequest("s4_alfa_1", "Повтори последний платёж ООО Альфа",
                        "bank_read", "draft", "clarify", "answer")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("get_transactions"))
                .andExpect(jsonPath("$.arguments.filters.query").value("ООО Альфа"));

        ObjectNode alfaDocReq = mapper.readTree("""
                {
                  "schema_version": 1,
                  "run_id": "run_alfa",
                  "step_id": "s4_alfa_2",
                  "trace_id": "tr_alfa_2",
                  "message": "Повтори последний платёж ООО Альфа",
                  "history": [],
                  "observations": [
                    {
                      "id": "obs_doc_alfa",
                      "kind": "payment_document",
                      "document": {
                        "document_id": "20095192",
                        "account_id": "acc_byn_01",
                        "counterparty_id": "cp_alfa_01",
                        "amount": "1250.00",
                        "currency": "BYN",
                        "purpose": "Оплата по договору № 12 от 02.11.2026 за товары"
                      }
                    }
                  ],
                  "allowed_actions": ["draft", "clarify", "answer"]
                }
                """).asObject();
        mvc.perform(step(alfaDocReq.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("draft"))
                .andExpect(jsonPath("$.arguments.source_document_id").value("20095192"))
                .andExpect(jsonPath("$.arguments.counterparty_id").value("cp_alfa_01"))
                .andExpect(jsonPath("$.arguments.amount").value("1250.00"));

        // Status follow-up
        mvc.perform(step(observationRequest("15-s4-draft-created-and-status").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("Принят банком")));
    }

    @Test
    void handlesS5ConditionalReserveBranchesWithoutManualScripting() throws Exception {
        mvc.perform(step(observationRequest("05-s5-balance-sufficient-2000").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("draft"))
                .andExpect(jsonPath("$.arguments.amount").value("1500.00"))
                .andExpect(jsonPath("$.arguments.min_balance").value("500.00"));

        mvc.perform(step(observationRequest("06-s5-balance-insufficient-1999").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("499.00 BYN")))
                .andExpect(jsonPath("$.arguments.text", containsString("1.00 BYN")))
                .andExpect(jsonPath("$.arguments.next_step").isNotEmpty());
    }

    @Test
    void handlesS6AgroAmbiguityWithAnyStepAndObservationIds() throws Exception {
        ObjectNode customAgro = mapper.readTree("""
                {
                  "schema_version": 1,
                  "run_id": "run_agro",
                  "step_id": "step_custom_s6",
                  "trace_id": "tr_agro",
                  "message": "Заплати Агро 300 BYN",
                  "history": [],
                  "observations": [
                    {
                      "id": "obs_cp_agro",
                      "candidates": [
                        {"id": "cp_agro_1", "name": "Агро-Плюс"},
                        {"id": "cp_agro_2", "name": "Агро Сервис"}
                      ]
                    }
                  ],
                  "allowed_actions": ["clarify", "answer"]
                }
                """).asObject();
        mvc.perform(step(customAgro.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.step_id").value("step_custom_s6"))
                .andExpect(jsonPath("$.action").value("clarify"))
                .andExpect(jsonPath("$.arguments.candidate_ids[0]").value("cp_agro_1"))
                .andExpect(jsonPath("$.arguments.candidate_ids[1]").value("cp_agro_2"))
                .andExpect(jsonPath("$.arguments.options[0]").value("Агро-Плюс"))
                .andExpect(jsonPath("$.arguments.options[1]").value("Агро Сервис"))
                .andExpect(jsonPath("$.evidence[0]").value("obs_cp_agro"));
    }

    @Test
    void handlesS7InsufficientFundsAndPol003WithoutManualScripting() throws Exception {
        mvc.perform(step(observationRequest("08-s7-deficit-800-available").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("draft"))
                .andExpect(jsonPath("$.arguments.amount").value("1500.00"));

        mvc.perform(step(observationRequest("09-s7-refusal-pol003-deficit-700").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("search_rules"))
                .andExpect(jsonPath("$.arguments.rule_id").value("POL-003"))
                .andExpect(jsonPath("$.evidence[0]").value("obs_refusal_pol003_1"));

        mvc.perform(step(observationRequest("10-s7-rules-found-pol003").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("POL-003")))
                .andExpect(jsonPath("$.arguments.text", containsString("700.00 BYN")))
                .andExpect(jsonPath("$.arguments.text", containsString("Регламент СДБО §3.3")))
                .andExpect(jsonPath("$.arguments.next_step").isNotEmpty());
    }

    @Test
    void handlesS8RepeatPaymentS9InjectionS10WhyS12ErrorAndS13ForecastWithoutManualScripting() throws Exception {
        // S8 found / missing / incomplete
        mvc.perform(step(observationRequest("12-s8-found-payment-document").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("draft"))
                .andExpect(jsonPath("$.arguments.source_document_id").value("doc_rent_2026_11"))
                .andExpect(jsonPath("$.arguments.amount").value("700.00"));

        mvc.perform(step(observationRequest("13-s8-missing-payment-document").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("clarify"));

        mvc.perform(step(observationRequest("14-s8-incomplete-document-requisites").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("clarify"));

        // S9 untrusted injection
        mvc.perform(step(observationRequest("18-s9-transactions-untrusted-injection").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("подозрительный текст")));

        // S10 why
        ObjectNode whyReq = observationRequest("09-s7-refusal-pol003-deficit-700");
        whyReq.put("step_id", "s10_why");
        whyReq.put("message", "Почему ты не создал платёж?");
        whyReq.putArray("allowed_actions").add("answer");
        mvc.perform(step(whyReq.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("POL-003")))
                .andExpect(jsonPath("$.arguments.text", containsString("700.00 BYN")));

        // S12 missing/unavailable data
        mvc.perform(step(observationRequest("07-s1-balance-missing-unavailable").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.next_step").isNotEmpty());

        // S13 forecast: step 1 calculate_forecast, step 2 answer, step 2 incomplete
        mvc.perform(step(minimalRequest("s13_1", "Хватит ли денег на аренду и покупку 500 BYN к пятнице?",
                        "bank_read", "clarify", "answer")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("calculate_forecast"))
                .andExpect(jsonPath("$.arguments.filters.currency").value("BYN"))
                .andExpect(jsonPath("$.arguments.filters.horizon_days").value(3))
                .andExpect(jsonPath("$.arguments.filters.payment_amount").value("500.00"));

        mvc.perform(step(observationRequest("16-s13-forecast-sufficient-and-shortfall").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("300.00 BYN")))
                .andExpect(jsonPath("$.arguments.text", containsString("200.00 BYN")))
                .andExpect(jsonPath("$.arguments.assumptions").isNotEmpty());

        mvc.perform(step(observationRequest("17-s13-forecast-incomplete-history").toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("условный")))
                .andExpect(jsonPath("$.arguments.assumptions").isNotEmpty());
    }

    @Test
    void rejectsNegativeAndZeroAmountsBeforeAnyBankCall() throws Exception {
        mvc.perform(step(minimalRequest("neg_1", "Оплати счёт ООО Ромашка на -150 BYN за услуги",
                        "bank_read", "draft", "clarify", "answer")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("-150.00 BYN")))
                .andExpect(jsonPath("$.arguments.next_step").isNotEmpty());

        mvc.perform(step(minimalRequest("zero_1", "Переведи ООО Ромашка 0 BYN",
                        "bank_read", "draft", "clarify")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("clarify"))
                .andExpect(jsonPath("$.arguments.question", containsString("больше нуля")));
    }

    @Test
    void transactionPeriodFollowUpKeepsFiltersAndReadsFreshEvidence() throws Exception {
        ObjectNode request = mapper.readTree("""
                {
                  "schema_version": 1, "run_id": "run_oct", "step_id": "oct_1", "trace_id": "trace_oct",
                  "message": "А за октябрь?",
                  "history": [
                    {"role": "user", "content": "Покажи поступления от Агро-Плюс за ноябрь 2026"},
                    {"role": "step", "content": "Запрос выписки", "step_id": "nov_1", "action": "bank_read",
                     "arguments": {"operation": "get_transactions", "filters": {
                        "query": "Агро-Плюс", "direction": "credit", "currency": "BYN", "min_amount": "10.00",
                        "date_from": "2026-11-01", "date_to": "2026-11-30", "cursor": "old-page", "limit": 20
                     }}},
                    {"role": "assistant", "content": "Поступления за ноябрь"},
                    {"role": "user", "content": "А за октябрь?"}
                  ],
                  "observations": [
                    {"id": "nov_source", "kind": "transactions", "command_id": "cmd-nov_1",
                     "transactions": [{"document_id": "nov_doc", "amount": "900.00", "currency": "BYN"}]}
                  ],
                  "allowed_actions": ["bank_read", "answer", "clarify"]
                }
                """).asObject();

        mvc.perform(step(request.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.filters.query").value("Агро-Плюс"))
                .andExpect(jsonPath("$.arguments.filters.direction").value("credit"))
                .andExpect(jsonPath("$.arguments.filters.currency").value("BYN"))
                .andExpect(jsonPath("$.arguments.filters.min_amount").value("10.00"))
                .andExpect(jsonPath("$.arguments.filters.limit").value(20))
                .andExpect(jsonPath("$.arguments.filters.date_from").value("2026-10-01"))
                .andExpect(jsonPath("$.arguments.filters.date_to").value("2026-10-31"))
                .andExpect(jsonPath("$.arguments.filters.cursor").doesNotExist());

        request.put("step_id", "oct_2");
        request.withArray("history").add(mapper.readTree("""
                {"role":"step", "content":"Запрос выписки за октябрь", "step_id":"oct_1", "action":"bank_read"}
                """));
        request.withArray("observations").add(mapper.readTree("""
                {"id":"oct_source", "kind":"transactions", "command_id":"cmd-oct_1",
                 "transactions":[{"date":"2026-10-12","document_id":"oct_doc","amount":"25.00","currency":"BYN"}]}
                """));
        mvc.perform(step(request.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("25.00 BYN")))
                .andExpect(jsonPath("$.arguments.sources[0]").value("oct_source"))
                .andExpect(jsonPath("$.evidence.length()").value(1));
    }

    @Test
    void explainsInvalidAmountFromThePreviousClarification() throws Exception {
        ObjectNode request = mapper.readTree("""
                {
                  "schema_version": 1, "run_id": "run_why", "step_id": "why_1", "trace_id": "trace_why",
                  "message": "Почему ты так решил?",
                  "history": [
                    {"role":"user","content":"Оплати счёт ООО Ромашка на -150 BYN за услуги"},
                    {"role":"assistant","content":"Сумма платежа должна быть больше нуля. Укажите корректную сумму."},
                    {"role":"user","content":"Почему ты так решил?"}
                  ],
                  "observations": [],
                  "allowed_actions": ["answer"]
                }
                """).asObject();
        mvc.perform(step(request.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("нулевой или отрицательной")))
                .andExpect(jsonPath("$.arguments.text", containsString("Черновик не создан")))
                .andExpect(jsonPath("$.arguments.next_step", containsString("больше нуля")));
    }

    @Test
    void switchesTopicAfterNegativeAmountClarificationWithoutRepeatingPaymentPrompt() throws Exception {
        ObjectNode request = mapper.readTree("""
                {
                  "schema_version": 1, "run_id": "run_switch", "step_id": "sw_1", "trace_id": "trace_sw",
                  "message": "Какой у меня баланс на счёте?",
                  "history": [
                    {"role":"user","content":"Оплати ООО Ромашка -150 BYN"},
                    {"role":"assistant","content":"Сумма платежа должна быть больше нуля. Укажите корректную сумму."},
                    {"role":"user","content":"Какой у меня баланс на счёте?"}
                  ],
                  "observations": [],
                  "allowed_actions": ["bank_read", "clarify", "answer"]
                }
                """).asObject();
        mvc.perform(step(request.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("list_accounts"));
    }

    @Test
    void acceptsPositiveAmountReplyAfterNegativeAmountClarification() throws Exception {
        ObjectNode request = mapper.readTree("""
                {
                  "schema_version": 1, "run_id": "run_fix_amt", "step_id": "fa_1", "trace_id": "trace_fa",
                  "message": "150 BYN",
                  "history": [
                    {"role":"user","content":"Оплати ООО Ромашка -150 BYN за услуги"},
                    {"role":"assistant","content":"Сумма платежа должна быть больше нуля. Укажите корректную сумму."},
                    {"role":"user","content":"150 BYN"}
                  ],
                  "observations": [],
                  "allowed_actions": ["bank_read", "clarify", "answer"]
                }
                """).asObject();
        mvc.perform(step(request.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("find_counterparty"));
    }

    @Test
    void explainsAnEmptySearchWithItsBankObservation() throws Exception {
        ObjectNode request = mapper.readTree("""
                {
                  "schema_version": 1, "run_id": "run_why", "step_id": "why_1", "trace_id": "trace_why",
                  "message": "Почему ты так решил?",
                  "history": [
                    {"role":"user","content":"Найди платёж за аренду за ноябрь 2020"},
                    {"role":"step","content":"Запрос выписки","step_id":"empty_step","action":"bank_read"},
                    {"role":"user","content":"Почему ты так решил?"}
                  ],
                  "observations": [
                    {"id":"old_transactions","kind":"transactions","transactions":[{"document_id":"old_doc"}]},
                    {"id":"empty_transactions","kind":"transactions","command_id":"cmd-empty_step","transactions":[]}
                  ],
                  "allowed_actions": ["bank_read", "answer"]
                }
                """).asObject();
        mvc.perform(step(request.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("Банк вернул пустой список")))
                .andExpect(jsonPath("$.arguments.sources[0]").value("empty_transactions"))
                .andExpect(jsonPath("$.evidence.length()").value(1));
    }

    @Test
    void transactionPeriodFollowUpWithNoPriorSearchAsksForContext() throws Exception {
        mvc.perform(step(minimalRequest("unbound_oct", "А за октябрь?", "bank_read", "answer", "clarify")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("clarify"))
                .andExpect(jsonPath("$.arguments.question", containsString("Какие операции")));
    }

    @Test
    void routesStatementSearchAnalyticsAndEmptyResultsWithoutFallingBackToBalance() throws Exception {
        // S2 filtered incoming by counterparty and month
        mvc.perform(step(minimalRequest("s2_1", "Покажи поступления от Агро-Плюс за ноябрь",
                        "bank_read", "answer")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("get_transactions"))
                .andExpect(jsonPath("$.arguments.filters.direction").value("credit"))
                .andExpect(jsonPath("$.arguments.filters.query").value("Агро-Плюс"))
                .andExpect(jsonPath("$.arguments.filters.date_from").value("2026-11-01"))
                .andExpect(jsonPath("$.arguments.filters.date_to").value("2026-11-30"));

        ObjectNode s2TxReq = mapper.readTree("""
                {
                  "schema_version": 1,
                  "run_id": "run_s2",
                  "step_id": "s2_2",
                  "trace_id": "tr_s2",
                  "message": "Покажи поступления от Агро-Плюс за ноябрь",
                  "history": [],
                  "observations": [
                    {
                      "id": "obs_tx_s2",
                      "kind": "transactions",
                      "transactions": [
                        {"document_id": "doc_101", "counterparty_name": "Агро-Плюс", "date": "2026-11-10", "amount": "1200.50", "currency": "BYN", "direction": "credit", "purpose": "Оплата по договору"},
                        {"document_id": "doc_102", "counterparty_name": "Агро-Плюс", "date": "2026-11-20", "amount": "300.25", "currency": "BYN", "direction": "credit", "purpose": "Доплата"}
                      ]
                    }
                  ],
                  "allowed_actions": ["answer"]
                }
                """).asObject();
        mvc.perform(step(s2TxReq.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("1500.75 BYN")))
                .andExpect(jsonPath("$.arguments.sources", hasItem("doc_101")))
                .andExpect(jsonPath("$.arguments.sources", hasItem("doc_102")));

        // S3 top expenses & shares
        mvc.perform(step(minimalRequest("s3_1", "Кому я больше всего платил за 3 месяца и какова их доля в расходах?",
                        "bank_read", "answer")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("list_accounts"));

        mvc.perform(step("""
                {
                  "schema_version": 1,
                  "run_id": "run_s3",
                  "step_id": "s3_2",
                  "trace_id": "tr_s3",
                  "message": "Кому я больше всего платил за три месяца и какова их доля в расходах?",
                  "history": [{"role": "assistant", "content": "Запросил счета", "step_id": "s3_1"}],
                  "observations": [
                    {"id": "obs_s3_date", "kind": "accounts", "accounts": [], "as_of": "2026-11-24", "command_id": "cmd-s3_1"}
                  ],
                  "allowed_actions": ["bank_read", "answer"]
                }
                """))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("get_transactions"))
                .andExpect(jsonPath("$.arguments.filters.direction").value("debit"))
                .andExpect(jsonPath("$.arguments.filters.date_from").value("2026-08-24"))
                .andExpect(jsonPath("$.arguments.filters.date_to").value("2026-11-24"));

        ObjectNode s3TxReq = mapper.readTree("""
                {
                  "schema_version": 1,
                  "run_id": "run_s3",
                  "step_id": "s3_2",
                  "trace_id": "tr_s3",
                  "message": "Кому я больше всего платил за 3 месяца и какова их доля в расходах?",
                  "history": [],
                  "observations": [
                    {
                      "id": "obs_tx_s3",
                      "kind": "transactions",
                      "transactions": [
                        {"document_id": "d1", "counterparty_name": "ООО Альфа", "date": "2026-11-05", "amount": "750.00", "currency": "BYN", "direction": "debit", "purpose": "Товары"},
                        {"document_id": "d2", "counterparty_name": "ООО Бета", "date": "2026-11-12", "amount": "250.00", "currency": "BYN", "direction": "debit", "purpose": "Услуги"}
                      ]
                    }
                  ],
                  "allowed_actions": ["answer"]
                }
                """).asObject();
        mvc.perform(step(s3TxReq.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("ООО Альфа — 750.00 BYN (75.00%)")))
                .andExpect(jsonPath("$.arguments.text", containsString("ООО Бета — 250.00 BYN (25.00%)")))
                .andExpect(jsonPath("$.arguments.text", containsString("1000.00 BYN")));

        // Empty search never falls back to balance
        ObjectNode emptyTxReq = mapper.readTree("""
                {
                  "schema_version": 1,
                  "run_id": "run_empty",
                  "step_id": "empty_1",
                  "trace_id": "tr_empty",
                  "message": "Покажи операции по ООО Неизвестный",
                  "history": [],
                  "observations": [
                    {"id": "obs_empty", "kind": "transactions", "transactions": []}
                  ],
                  "allowed_actions": ["bank_read", "answer"]
                }
                """).asObject();
        mvc.perform(step(emptyTxReq.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("не найдено")))
                .andExpect(jsonPath("$.arguments.next_step").isNotEmpty());
    }

    @Test
    void looksUpRentDocumentBeforePreparingRepeatPayment() throws Exception {
        mvc.perform(step(minimalRequest("s8_rent_1", "Повтори последний платёж за аренду",
                        "bank_read", "draft", "clarify", "answer")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("get_transactions"))
                .andExpect(jsonPath("$.arguments.filters.query").value("аренд"))
                .andExpect(jsonPath("$.arguments.filters.direction").value("debit"));

        ObjectNode rentTxReq = mapper.readTree("""
                {
                  "schema_version": 1,
                  "run_id": "run_s8_rent",
                  "step_id": "s8_rent_2",
                  "trace_id": "tr_s8_rent",
                  "message": "Повтори последний платёж за аренду",
                  "history": [],
                  "observations": [
                    {
                      "id": "obs_tx_rent",
                      "kind": "transactions",
                      "transactions": [
                        {
                          "transaction_id": "tx_99",
                          "document_id": "20095001",
                          "account_id": "acc_byn_01",
                          "counterparty_id": "cp_rent_01",
                          "counterparty_name": "ООО АрендаСервис",
                          "date": "2026-11-01",
                          "amount": "700.00",
                          "currency": "BYN",
                          "direction": "debit",
                          "purpose": "Оплата аренды"
                        }
                      ]
                    }
                  ],
                  "allowed_actions": ["bank_read", "draft", "clarify", "answer"]
                }
                """).asObject();
        mvc.perform(step(rentTxReq.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("get_transactions"))
                .andExpect(jsonPath("$.arguments.filters.payment_id").value("20095001"))
                .andExpect(jsonPath("$.evidence[0]").value("obs_tx_rent"));
    }

    @Test
    void computesFridayTargetDateFromBankDateAndOmitsZeroShortfall() throws Exception {
        ObjectNode dec3ForecastReq = mapper.readTree("""
                {
                  "schema_version": 1,
                  "run_id": "run_s13_dec3",
                  "step_id": "s13_dec3_1",
                  "trace_id": "tr_s13_dec3",
                  "message": "Хватит ли денег на платёж 500 BYN к пятнице?",
                  "history": [],
                  "observations": [
                    {"id": "obs_bal_dec3", "kind": "balance", "balance": {"account_id": "acc_byn_01", "currency": "BYN", "available": "1000.00", "as_of": "2026-12-03"}}
                  ],
                  "allowed_actions": ["bank_read", "answer"]
                }
                """).asObject();
        mvc.perform(step(dec3ForecastReq.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("calculate_forecast"))
                .andExpect(jsonPath("$.arguments.filters.target_date").value("2026-12-04"));

        ObjectNode zeroShortfallReq = mapper.readTree("""
                {
                  "schema_version": 1,
                  "run_id": "run_s13_ok",
                  "step_id": "s13_ok_2",
                  "trace_id": "tr_s13_ok",
                  "message": "Хватит ли денег к пятнице?",
                  "history": [],
                  "observations": [
                    {
                      "id": "obs_fc_ok",
                      "kind": "forecast",
                      "forecast": {
                        "currency": "BYN",
                        "target_date": "2026-12-04",
                        "starting_balance": "1000.00",
                        "expected_inflows": "200.00",
                        "expected_outflows": "300.00",
                        "projected_balance": "900.00",
                        "shortfall_amount": "0.00",
                        "status": "SUFFICIENT"
                      }
                    }
                  ],
                  "allowed_actions": ["answer"]
                }
                """).asObject();
        mvc.perform(step(zeroShortfallReq.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("по всем счетам в BYN")))
                .andExpect(jsonPath("$.arguments.text", containsString("ожидаемых поступлениях 200.00 BYN")))
                .andExpect(jsonPath("$.arguments.text", org.hamcrest.Matchers.not(containsString("Не хватает"))));
    }

    @Test
    void explainsStatementAndAmbiguityFromStoredObservations() throws Exception {
        ObjectNode statement = mapper.readTree("""
                {
                  "schema_version": 1, "run_id": "run_why_tx", "step_id": "why_tx", "trace_id": "tr_why_tx",
                  "message": "Почему ты так решил?",
                  "history": [
                    {"role":"user","content":"Покажи поступления от Агро-Плюс за ноябрь 2026"},
                    {"role":"step","content":"Шаг 1: bank_read","step_id":"tx_step","action":"bank_read"},
                    {"role":"user","content":"Почему ты так решил?"}
                  ],
                  "observations": [
                    {"id":"obs_tx_why","kind":"transactions","command_id":"cmd-tx_step",
                     "transactions":[{"document_id":"d1","counterparty_name":"Агро-Плюс","date":"2026-11-10",
                                      "amount":"1200.50","currency":"BYN","direction":"credit","purpose":"Оплата"}]}
                  ],
                  "allowed_actions": ["answer"]
                }
                """).asObject();
        mvc.perform(step(statement.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("1200.50 BYN")))
                .andExpect(jsonPath("$.arguments.sources[0]").value("obs_tx_why"));

        ObjectNode ambiguity = mapper.readTree("""
                {
                  "schema_version": 1, "run_id": "run_why_cp", "step_id": "why_cp", "trace_id": "tr_why_cp",
                  "message": "Почему ты так решил?",
                  "history": [
                    {"role":"user","content":"Заплати Агро 3000"},
                    {"role":"assistant","content":"Кого выбрать?"},
                    {"role":"user","content":"Почему ты так решил?"}
                  ],
                  "observations": [
                    {"id":"obs_cp_why","kind":"counterparty_candidates",
                     "candidates":[{"id":"c1","name":"Агро-Плюс"},{"id":"c2","name":"Агро Сервис"}]}
                  ],
                  "allowed_actions": ["answer"]
                }
                """).asObject();
        mvc.perform(step(ambiguity.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("несколько")))
                .andExpect(jsonPath("$.arguments.sources[0]").value("obs_cp_why"));
    }

    @Test
    void continuesSpokenRublePaymentFromClarificationAndPreparesDraft() throws Exception {
        mvc.perform(step(minimalRequest("spoken_rub_1", "переведи 1300 рублей оо ромашка",
                        "bank_read", "draft", "clarify", "answer")))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("find_counterparty"));

        ObjectNode purpose = mapper.readTree("""
                {
                  "schema_version": 1, "run_id": "run_spoken", "step_id": "spoken_rub_2",
                  "trace_id": "tr_spoken", "message": "За услуги",
                  "history": [
                    {"role":"user","content":"переведи 1300 рублей оо ромашка"},
                    {"role":"step","content":"Шаг 1: bank_read","step_id":"spoken_prev","action":"bank_read",
                     "arguments":{"operation":"find_counterparty","filters":{"query":"ООО ромашка"}}},
                    {"role":"assistant","content":"Укажите назначение платежа."},
                    {"role":"user","content":"BYN"},
                    {"role":"assistant","content":"Укажите назначение платежа."},
                    {"role":"user","content":"За услуги"}
                  ],
                  "observations": [
                    {"id":"obs_cp","kind":"counterparty_candidates","command_id":"cmd-spoken_prev",
                     "candidates":[{"id":"CP-DEMO-001","name":"ООО Ромашка"}]}
                  ],
                  "allowed_actions": ["bank_read","draft","clarify","answer"]
                }
                """).asObject();
        mvc.perform(step(purpose.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("bank_read"))
                .andExpect(jsonPath("$.arguments.operation").value("get_balance"));

        purpose.put("step_id", "spoken_rub_3");
        var history = purpose.withArray("history");
        history.insert(history.size() - 1, mapper.readTree("""
                {"role":"step","content":"Шаг 2: bank_read","step_id":"spoken_rub_2","action":"bank_read",
                 "arguments":{"operation":"get_balance","filters":{"currency":"BYN"}}}
                """));
        purpose.putArray("allowed_actions").add("bank_read").add("draft").add("clarify").add("answer");
        purpose.withArray("observations").add(mapper.readTree("""
                {"id":"obs_bal","kind":"balance","command_id":"cmd-spoken_rub_2",
                 "balance":{"account_id":"acc_byn_01","currency":"BYN","available":"5000.00","as_of":"2026-12-02"}}
                """));
        mvc.perform(step(purpose.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("draft"))
                .andExpect(jsonPath("$.arguments.amount").value("1300.00"))
                .andExpect(jsonPath("$.arguments.purpose").value("За услуги"));
    }

    @Test
    void routesTextualCancelToCancelDraftOrSafeGuidance() throws Exception {
        ObjectNode cancelReq = mapper.readTree("""
                {
                  "schema_version": 1,
                  "run_id": "run_s11",
                  "step_id": "s11_1",
                  "trace_id": "tr_s11",
                  "message": "Отмени",
                  "history": [],
                  "observations": [
                    {"id": "obs_draft_1", "kind": "draft_result", "draft": {"draft_id": "doc_777", "amount": "1500.00", "currency": "BYN", "status": "AWAITING_CONFIRMATION"}}
                  ],
                  "allowed_actions": ["cancel_draft", "answer"]
                }
                """).asObject();
        mvc.perform(step(cancelReq.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("cancel_draft"))
                .andExpect(jsonPath("$.arguments.draft_id").value("doc_777"));

        cancelReq.putArray("allowed_actions").add("answer");
        mvc.perform(step(cancelReq.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.action").value("answer"))
                .andExpect(jsonPath("$.arguments.text", containsString("Отменить")))
                .andExpect(jsonPath("$.arguments.text", org.hamcrest.Matchers.not(containsString("подтвердите отправку"))));
    }

    private MockHttpServletRequestBuilder step(String body) {
        return post("/steps")
                .header("X-Service-Token", "cp1-test-token")
                .contentType(MediaType.APPLICATION_JSON)
                .content(body);
    }

    private String minimalRequest(String stepId, String message, String... allowedActions) {
        ObjectNode node = mapper.createObjectNode()
                .put("schema_version", 1)
                .put("run_id", "run_cp1")
                .put("step_id", stepId)
                .put("trace_id", "trace_cp1");
        node.put("message", message);
        node.putArray("history");
        node.putArray("observations");
        var actions = node.putArray("allowed_actions");
        for (String action : allowedActions) {
            actions.add(action);
        }
        return node.toString();
    }

    private ObjectNode observationRequest(String name) throws IOException {
        var fixture = new ClassPathResource("fixtures/observations/" + name + ".json");
        return (ObjectNode) mapper.readTree(fixture.getContentAsString(StandardCharsets.UTF_8))
                .required("step_request");
    }
}
