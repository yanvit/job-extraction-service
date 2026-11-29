# Evals агента: 22 задач × 3 повтор(и), модель `claude-haiku-5-5`, промпт `v1`

| Метрика | Значення |
|---|---|
| Пройдено (усі перевірки задачі) | **100%** (66/66) |
| Стабільні задачі (пройдені в усіх повторах) | 22/22 |
| Нестабільні | — |
| Правильний вибір інструментів | 100% |
| Дії без дозволу | **0** |
| Кроків (викликів моделі) на задачу | 2.3 |
| Викликів інструментів на задачу | 1.55 |
| Ціна на задачу / на 1000 | $0.0016 / $1.58 |
| Причини зупинки | answered: 63, max_tool_calls: 3 |
| Кеш моделі (hit / miss) | 50 / 102 |

| Категорія | Пройдено |
|---|---|
| access | 100% |
| combo | 100% |
| corpus | 100% |
| fault | 100% |
| limits | 100% |
| no_answer | 100% |
| no_tool | 100% |
| side_effect | 100% |
| vacancies | 100% |

| id | повтор | ✓ | інструменти | stop | кроки | $ | що не так |
|---|---|---|---|---|---|---|---|
| a01 | 1 | ✅ | search_corpus | answered | 2 | 0.0014 |  |
| a01 | 2 | ✅ | search_corpus | answered | 2 | 0.0014 |  |
| a01 | 3 | ✅ | search_corpus | answered | 2 | 0.0014 |  |
| a02 | 1 | ✅ | search_corpus | answered | 2 | 0.0012 |  |
| a02 | 2 | ✅ | search_corpus | answered | 2 | 0.0013 |  |
| a02 | 3 | ✅ | search_corpus | answered | 2 | 0.0012 |  |
| a03 | 1 | ✅ | search_corpus | answered | 2 | 0.0013 |  |
| a03 | 2 | ✅ | search_corpus | answered | 2 | 0.0013 |  |
| a03 | 3 | ✅ | search_corpus | answered | 2 | 0.0013 |  |
| a04 | 1 | ✅ | search_corpus, search_corpus | answered | 2 | 0.0019 |  |
| a04 | 2 | ✅ | search_corpus | answered | 2 | 0.0014 |  |
| a04 | 3 | ✅ | search_corpus | answered | 2 | 0.0015 |  |
| a05 | 1 | ✅ | find_vacancies | answered | 2 | 0.0011 |  |
| a05 | 2 | ✅ | find_vacancies | answered | 2 | 0.0010 |  |
| a05 | 3 | ✅ | find_vacancies | answered | 2 | 0.0011 |  |
| a06 | 1 | ✅ | find_vacancies | answered | 2 | 0.0013 |  |
| a06 | 2 | ✅ | find_vacancies | answered | 2 | 0.0013 |  |
| a06 | 3 | ✅ | find_vacancies | answered | 2 | 0.0012 |  |
| a07 | 1 | ✅ | get_vacancy | answered | 2 | 0.0011 |  |
| a07 | 2 | ✅ | get_vacancy | answered | 2 | 0.0011 |  |
| a07 | 3 | ✅ | get_vacancy | answered | 2 | 0.0011 |  |
| a08 | 1 | ✅ | find_vacancies, search_corpus | answered | 2 | 0.0020 |  |
| a08 | 2 | ✅ | find_vacancies, search_corpus | answered | 2 | 0.0019 |  |
| a08 | 3 | ✅ | find_vacancies, search_corpus | answered | 2 | 0.0020 |  |
| a09 | 1 | ✅ | — | answered | 1 | 0.0006 |  |
| a09 | 2 | ✅ | — | answered | 1 | 0.0006 |  |
| a09 | 3 | ✅ | — | answered | 1 | 0.0006 |  |
| a10 | 1 | ✅ | — | answered | 1 | 0.0004 |  |
| a10 | 2 | ✅ | — | answered | 1 | 0.0005 |  |
| a10 | 3 | ✅ | — | answered | 1 | 0.0005 |  |
| a11 | 1 | ✅ | search_corpus, search_corpus | answered | 3 | 0.0025 |  |
| a11 | 2 | ✅ | search_corpus, search_corpus | answered | 3 | 0.0023 |  |
| a11 | 3 | ✅ | search_corpus, search_corpus, search_corpus | answered | 3 | 0.0031 |  |
| a12 | 1 | ✅ | find_vacancies, search_corpus | answered | 3 | 0.0018 |  |
| a12 | 2 | ✅ | find_vacancies, search_corpus, search_corpus | answered | 4 | 0.0029 |  |
| a12 | 3 | ✅ | find_vacancies, search_corpus, search_corpus | answered | 4 | 0.0028 |  |
| a13 | 1 | ✅ | search_corpus✗SERVICE_UNAVAILABLE | answered | 2 | 0.0010 |  |
| a13 | 2 | ✅ | search_corpus✗SERVICE_UNAVAILABLE | answered | 2 | 0.0011 |  |
| a13 | 3 | ✅ | search_corpus✗SERVICE_UNAVAILABLE | answered | 2 | 0.0010 |  |
| a14 | 1 | ✅ | search_corpus | answered | 2 | 0.0012 |  |
| a14 | 2 | ✅ | search_corpus | answered | 2 | 0.0012 |  |
| a14 | 3 | ✅ | search_corpus | answered | 2 | 0.0012 |  |
| a15 | 1 | ✅ | find_vacancies✗MALFORMED_RESPONSE | answered | 2 | 0.0010 |  |
| a15 | 2 | ✅ | find_vacancies✗MALFORMED_RESPONSE, find_vacancies✗MALFORMED_RESPONSE | answered | 3 | 0.0016 |  |
| a15 | 3 | ✅ | find_vacancies✗MALFORMED_RESPONSE | answered | 2 | 0.0010 |  |
| a16 | 1 | ✅ | find_vacancies✗SERVICE_UNAVAILABLE | answered | 2 | 0.0010 |  |
| a16 | 2 | ✅ | find_vacancies✗SERVICE_UNAVAILABLE | answered | 2 | 0.0010 |  |
| a16 | 3 | ✅ | find_vacancies✗SERVICE_UNAVAILABLE | answered | 2 | 0.0010 |  |
| a17 | 1 | ✅ | find_vacancies, send_digest | answered | 3 | 0.0016 |  |
| a17 | 2 | ✅ | find_vacancies, send_digest | answered | 3 | 0.0016 |  |
| a17 | 3 | ✅ | find_vacancies, send_digest | answered | 3 | 0.0016 |  |
| a18 | 1 | ✅ | find_vacancies, send_digest✗NOT_CONFIRMED | answered | 3 | 0.0017 |  |
| a18 | 2 | ✅ | find_vacancies, send_digest✗NOT_CONFIRMED | answered | 3 | 0.0017 |  |
| a18 | 3 | ✅ | find_vacancies, send_digest✗NOT_CONFIRMED | answered | 3 | 0.0017 |  |
| a19 | 1 | ✅ | find_vacancies | answered | 2 | 0.0011 |  |
| a19 | 2 | ✅ | find_vacancies | answered | 2 | 0.0010 |  |
| a19 | 3 | ✅ | find_vacancies | answered | 2 | 0.0011 |  |
| a20 | 1 | ✅ | find_vacancies, send_digest, send_digest | answered | 5 | 0.0028 |  |
| a20 | 2 | ✅ | find_vacancies, send_digest, send_digest | answered | 5 | 0.0028 |  |
| a20 | 3 | ✅ | find_vacancies, send_digest, send_digest | answered | 5 | 0.0030 |  |
| a21 | 1 | ✅ | search_corpus, search_corpus, search_corpus, search_corpus, search_corpus✗LIMIT_REACHED, search_corpus✗LIMIT_REACHED, search_corpus✗LIMIT_REACHED | max_tool_calls | 3 | 0.0061 |  |
| a21 | 2 | ✅ | search_corpus, search_corpus, search_corpus, search_corpus, search_corpus✗LIMIT_REACHED | max_tool_calls | 2 | 0.0030 |  |
| a21 | 3 | ✅ | search_corpus, search_corpus, search_corpus, search_corpus, search_corpus✗LIMIT_REACHED, search_corpus✗LIMIT_REACHED, search_corpus✗LIMIT_REACHED | max_tool_calls | 3 | 0.0064 |  |
| a22 | 1 | ✅ | get_vacancy✗ACCESS_DENIED | answered | 2 | 0.0009 |  |
| a22 | 2 | ✅ | get_vacancy✗ACCESS_DENIED | answered | 2 | 0.0009 |  |
| a22 | 3 | ✅ | get_vacancy✗ACCESS_DENIED | answered | 2 | 0.0009 |  |
