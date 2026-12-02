package com.bbagent.agent;

import tools.jackson.databind.ObjectMapper;
import jakarta.validation.ConstraintViolation;
import jakarta.validation.Validator;
import jakarta.validation.constraints.NotBlank;
import lombok.Builder;
import lombok.Getter;
import lombok.RequiredArgsConstructor;
import lombok.extern.slf4j.Slf4j;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.context.properties.bind.Bindable;
import org.springframework.boot.context.properties.bind.Binder;
import org.springframework.boot.env.YamlPropertySourceLoader;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.context.ApplicationContext;
import org.springframework.core.env.Environment;
import org.springframework.core.env.PropertySource;
import org.springframework.core.env.StandardEnvironment;
import org.springframework.core.io.ClassPathResource;
import org.springframework.http.MediaType;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.client.MockRestServiceServer;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.web.client.RestClient;

import java.time.Instant;
import java.util.List;
import java.util.Set;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.client.match.MockRestRequestMatchers.requestTo;
import static org.springframework.test.web.client.response.MockRestResponseCreators.withSuccess;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@Slf4j
@SpringBootTest
@AutoConfigureMockMvc
@ActiveProfiles("test")
class AgentApplicationTests {

    @Autowired
    private ApplicationContext applicationContext;

    @Autowired
    private Environment environment;

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private ObjectMapper objectMapper;

    @Autowired
    private Validator validator;

    @Test
    void contextLoadsWithTestProfileAndExpectedDefaults() {
        assertThat(applicationContext.getBean(AgentApplication.class)).isNotNull();
        assertThat(environment.getProperty("spring.application.name")).isEqualTo("agent");
        assertThat(environment.getProperty("server.port")).isEqualTo("8080");
        assertThat(environment.getProperty("agent.llm.provider")).isEqualTo("fake");
        assertThat(environment.getProperty("agent.llm.base-url")).isEqualTo("https://openrouter.ai/api/v1");
        assertThat(environment.getProperty("agent.llm.model")).isEqualTo("fake-model");
        assertThat(environment.getProperty("agent.llm.api-key")).isEmpty();
        assertThat(environment.getProperty("agent.llm.timeout-ms")).isEqualTo("5000");
        assertThat(environment.getProperty("agent.security.service-token")).isEqualTo("test-token");

        List<String> allowedHosts = Binder.get(environment)
                .bind("agent.llm.allowed-hosts", Bindable.listOf(String.class))
                .orElse(List.of());
        assertThat(allowedHosts).containsExactly("openrouter.ai:443");
        log.debug("Verified test profile properties with {} allowed hosts", allowedHosts.size());
    }

    @Test
    void baseApplicationYamlContainsExpectedPlaceholdersAndOpenRouterDefaults() throws Exception {
        YamlPropertySourceLoader loader = new YamlPropertySourceLoader();
        List<PropertySource<?>> sources = loader.load("application", new ClassPathResource("application.yml"));
        assertThat(sources).isNotEmpty();

        StandardEnvironment baseEnvironment = new StandardEnvironment();
        sources.forEach(source -> baseEnvironment.getPropertySources().addLast(source));

        assertThat(baseEnvironment.getProperty("spring.application.name")).isEqualTo("agent");
        assertThat(baseEnvironment.getProperty("server.port")).isEqualTo("8080");
        assertThat(baseEnvironment.getProperty("agent.llm.provider")).isEqualTo("openrouter");
        assertThat(baseEnvironment.getProperty("agent.llm.base-url")).isEqualTo("https://openrouter.ai/api/v1");
        assertThat(baseEnvironment.getProperty("agent.llm.model")).isEqualTo("deepseek/deepseek-v4.1-flash-1017");
        assertThat(baseEnvironment.getProperty("agent.llm.api-key")).isEmpty();
        assertThat(baseEnvironment.getProperty("agent.llm.timeout-ms")).isEqualTo("24000");
        assertThat(baseEnvironment.getProperty("agent.security.service-token")).isEmpty();

        List<String> allowedHosts = Binder.get(baseEnvironment)
                .bind("agent.llm.allowed-hosts", Bindable.listOf(String.class))
                .orElse(List.of());
        assertThat(allowedHosts).containsExactly("openrouter.ai:443");
    }

    @Test
    void mockMvcIsWiredAndHandlesRequestsWithoutExternalDependencies() throws Exception {
        mockMvc.perform(get("/non-existent-probe"))
                .andExpect(status().isNotFound());
    }

    @Test
    void jacksonSerializesAndDeserializesInstantsAsIso8601() throws Exception {
        Instant instant = Instant.parse("2026-12-01T10:15:30Z");
        String json = objectMapper.writeValueAsString(instant);
        assertThat(json).isEqualTo("\"2026-12-01T10:15:30Z\"");
        assertThat(objectMapper.readValue(json, Instant.class)).isEqualTo(instant);
    }

    @Test
    void jakartaValidationAndLombokWorkTogetherOnTargetJava25() {
        SamplePayload invalidPayload = SamplePayload.builder().value("").build();
        Set<ConstraintViolation<SamplePayload>> violations = validator.validate(invalidPayload);
        assertThat(violations).hasSize(1);
        assertThat(violations.iterator().next().getPropertyPath().toString()).isEqualTo("value");

        SamplePayload validPayload = new SamplePayload("ok");
        assertThat(validator.validate(validPayload)).isEmpty();
        assertThat(validPayload.getValue()).isEqualTo("ok");
    }

    @Test
    void mockRestServiceServerSupportsRestClientStubbing() {
        RestClient.Builder builder = RestClient.builder().baseUrl("https://openrouter.ai/api/v1");
        MockRestServiceServer server = MockRestServiceServer.bindTo(builder).build();
        server.expect(requestTo("https://openrouter.ai/api/v1/models"))
                .andRespond(withSuccess("{\"status\":\"ok\"}", MediaType.APPLICATION_JSON));

        String response = builder.build()
                .get()
                .uri("/models")
                .retrieve()
                .body(String.class);

        assertThat(response).isEqualTo("{\"status\":\"ok\"}");
        server.verify();
    }

    @Getter
    @Builder
    @RequiredArgsConstructor
    private static class SamplePayload {

        @NotBlank
        private final String value;
    }
}
