package com.bbagent.agent.step.adapter.llm.live;

import com.bbagent.agent.step.adapter.llm.fake.FakeLlmClient;
import com.bbagent.agent.step.application.port.LlmClient;
import com.bbagent.agent.step.application.port.LlmPrompt;
import com.bbagent.agent.step.application.port.LlmRawOutput;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.boot.autoconfigure.AutoConfigurations;
import org.springframework.boot.jackson.autoconfigure.JacksonAutoConfiguration;
import org.springframework.boot.test.context.ConfigDataApplicationContextInitializer;
import org.springframework.boot.test.context.runner.ApplicationContextRunner;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

import static org.assertj.core.api.Assertions.assertThat;

class LiveLlmConfigurationTest {

    private final ApplicationContextRunner baseRunner = new ApplicationContextRunner()
            .withInitializer(new ConfigDataApplicationContextInitializer())
            .withConfiguration(AutoConfigurations.of(JacksonAutoConfiguration.class))
            .withUserConfiguration(LiveLlmConfiguration.class, FakeLlmClient.class);

    @Test
    void openRouterProviderPinsTheExternalEndpoint() {
        baseRunner.withPropertyValues("agent.llm.base-url=https://override.invalid/v1",
                        "agent.llm.allowed-hosts=override.invalid")
                .run(context -> {
                    var properties = context.getBean(LiveLlmProperties.class);
                    assertThat(properties.getBaseUrl()).isEqualTo("https://openrouter.ai/api/v1");
                    assertThat(properties.getAllowedHosts()).containsExactly("openrouter.ai:443");
                    assertThat(properties.isAllowOpenRouter()).isTrue();
                });
    }

    @ParameterizedTest
    @ValueSource(strings = {"timeout-ms", "connect-timeout-ms"})
    void rejectsNonpositiveTimeoutOnStartup(String property) {
        String key = "agent.llm." + property;
        baseRunner.withPropertyValues("agent.llm.provider=openai-compatible", key + "=0")
                .run(context -> {
                    assertThat(context).hasFailed();
                    assertThat(context.getStartupFailure())
                            .hasRootCauseInstanceOf(IllegalArgumentException.class)
                            .hasRootCauseMessage(key + " must be positive");
                });
    }

    @Test
    void testProfileActivatesFakeClientAndDisablesLiveClient() {
        baseRunner.withPropertyValues("spring.profiles.active=test")
                .run(context -> {
                    assertThat(context).hasSingleBean(LlmClient.class);
                    assertThat(context).hasSingleBean(FakeLlmClient.class);
                    assertThat(context).doesNotHaveBean(LiveLlmClient.class);

                    LiveLlmProperties properties = context.getBean(LiveLlmProperties.class);
                    assertThat(properties.getProvider()).isEqualTo("fake");
                    assertThat(properties.getBaseUrl()).isEqualTo("https://openrouter.ai/api/v1");
                    assertThat(properties.getModel()).isEqualTo("fake-model");
                    assertThat(properties.getApiKey()).isEmpty();
                    assertThat(properties.getTimeoutMs()).isEqualTo(5000L);
                    assertThat(properties.getAllowedHosts()).containsExactly("openrouter.ai:443");
                });
    }

    @Test
    void defaultProfileActivatesLiveClientAndDisablesFakeClient() {
        baseRunner.run(context -> {
            assertThat(context).hasSingleBean(LlmClient.class);
            assertThat(context).hasSingleBean(LiveLlmClient.class);
            assertThat(context).doesNotHaveBean(FakeLlmClient.class);

            LiveLlmProperties properties = context.getBean(LiveLlmProperties.class);
            assertThat(properties.getProvider()).isEqualTo("openrouter");
            assertThat(properties.getBaseUrl()).isEqualTo("https://openrouter.ai/api/v1");
            assertThat(properties.getModel()).isEqualTo("deepseek/deepseek-v4.1-flash-1017");
            assertThat(properties.getApiKey()).isEmpty();
            assertThat(properties.getTimeoutMs()).isEqualTo(24_000L);
            assertThat(properties.getAllowedHosts()).containsExactly("openrouter.ai:443");
        });
    }

    @Test
    void explicitLiveProviderOverridesTestProfile() {
        baseRunner.withPropertyValues(
                        "spring.profiles.active=test",
                        "agent.llm.provider=openai-compatible",
                        "agent.llm.base-url=https://llm.contour.local/v1",
                        "agent.llm.model=qwen2.5-32b",
                        "agent.llm.api-key=super-secret-contour-key",
                        "agent.llm.timeout-ms=12000",
                        "agent.llm.connect-timeout-ms=3000",
                        "agent.llm.allowed-hosts=llm.contour.local,localhost",
                        "agent.llm.chat-completions-path=/chat/completions",
                        "agent.llm.auth-header-name=X-Contour-Key",
                        "agent.llm.auth-scheme=",
                        "agent.llm.temperature=0.05",
                        "agent.llm.response-format-type=json_object"
                )
                .run(context -> {
                    assertThat(context).hasSingleBean(LlmClient.class);
                    assertThat(context).hasSingleBean(LiveLlmClient.class);
                    assertThat(context).doesNotHaveBean(FakeLlmClient.class);

                    LiveLlmProperties properties = context.getBean(LiveLlmProperties.class);
                    assertThat(properties.getProvider()).isEqualTo("openai-compatible");
                    assertThat(properties.getBaseUrl()).isEqualTo("https://llm.contour.local/v1");
                    assertThat(properties.getModel()).isEqualTo("qwen2.5-32b");
                    assertThat(properties.getApiKey()).isEqualTo("super-secret-contour-key");
                    assertThat(properties.getTimeoutMs()).isEqualTo(12_000L);
                    assertThat(properties.getConnectTimeoutMs()).isEqualTo(3000L);
                    assertThat(properties.getAllowedHosts()).containsExactly("llm.contour.local", "localhost");
                    assertThat(properties.getChatCompletionsPath()).isEqualTo("/chat/completions");
                    assertThat(properties.getAuthHeaderName()).isEqualTo("X-Contour-Key");
                    assertThat(properties.getAuthScheme()).isEmpty();
                    assertThat(properties.getTemperature()).isEqualTo(0.05);
                    assertThat(properties.getResponseFormatType()).isEqualTo("json_object");
                    assertThat(properties.toString())
                            .doesNotContain("super-secret-contour-key")
                            .contains("apiKeyConfigured=true");
                });
    }

    @Test
    void profileConditionWithoutYamlDisablesLiveClientOnTestAndFakeProfiles() {
        ApplicationContextRunner minimalRunner = new ApplicationContextRunner()
                .withUserConfiguration(LiveLlmConfiguration.class);

        minimalRunner.withPropertyValues("spring.profiles.active=test")
                .run(context -> assertThat(context).doesNotHaveBean(LiveLlmClient.class));

        minimalRunner.withPropertyValues("spring.profiles.active=fake")
                .run(context -> assertThat(context).doesNotHaveBean(LiveLlmClient.class));

        minimalRunner.run(context -> assertThat(context).hasSingleBean(LiveLlmClient.class));
    }

    @Test
    void customLlmClientBeanCausesLiveConfigurationToBackOff() {
        new ApplicationContextRunner()
                .withInitializer(new ConfigDataApplicationContextInitializer())
                .withConfiguration(AutoConfigurations.of(JacksonAutoConfiguration.class))
                .withUserConfiguration(CustomClientConfig.class, LiveLlmConfiguration.class)
                .run(context -> {
                    assertThat(context).hasSingleBean(LlmClient.class);
                    assertThat(context).doesNotHaveBean(LiveLlmClient.class);
                    assertThat(context.getBean(LlmClient.class).generate(new LlmPrompt("sys", "ctx")).content())
                            .isEqualTo("custom");
                });
    }

    @Configuration
    static class CustomClientConfig {

        @Bean
        LlmClient customLlmClient() {
            return prompt -> LlmRawOutput.of("custom");
        }
    }
}
