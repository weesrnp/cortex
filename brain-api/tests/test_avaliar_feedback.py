"""Separação dos pares do avaliar_feedback.py: nota que mudou de pasta continua valendo; nota fora do índice ou
revogada sai da conta."""
from tests.avaliar_feedback import separar


def test_nota_movida_vale_pelo_stem_e_fora_do_indice_ou_revogada_sai_da_conta():
    pares = [
        ("vacina rotavírus", "pasta_antiga/Regras_Aprazamento.md", None),
        ("vacina rotavírus", "pasta_nova/Regras_Aprazamento.md", None),  # mesma nota, outro caminho: conta uma vez
        ("rede mikrotik", "11_Infra/Unidade_01.md", None),
        ("cidadãos vinculados", "DW/tb_acomp.md", {"include": ["DW"]}),
    ]
    notas = {"Regras_Aprazamento": False, "tb_acomp": True}
    medir, sumiu, revogada = separar(pares, notas)
    assert medir == [("vacina rotavírus", "Regras_Aprazamento", None)]
    assert sumiu == [("rede mikrotik", "11_Infra/Unidade_01.md")]
    assert revogada == [("cidadãos vinculados", "DW/tb_acomp.md")]
