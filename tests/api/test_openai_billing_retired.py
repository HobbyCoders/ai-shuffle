"""OpenAI API billing has no routes; subscription and other billing routes remain."""




def test_provider_operations_share_the_neutral_lock():
    from app.api import model_providers, provider_balances
    from app.core.provider_locks import operation_lock

    assert model_providers.operation_lock is provider_balances.operation_lock is operation_lock
    assert operation_lock("provider-a") is operation_lock("provider-a")
    assert operation_lock("provider-a") is not operation_lock("provider-b")
